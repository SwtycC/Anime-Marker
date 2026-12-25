"""SQLite 数据访问层。

对外只暴露仓储方法，UI 不直接操作 SQL；meta 表存 schema_version 供迁移。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, fields as dc_fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from app.utils.paths import database_path

log = logging.getLogger(__name__)

SCHEMA_VERSION = 17

#: 把收藏缓存里的状态写回 `subjects.collect_type`（同步与 v10 迁移共用）。
#: 仅当 `collection_updated_at` 晚于本地 `local_at` 时保留本地显式值；
#: 任一时间为空按未知处理照旧覆盖；用 `datetime()` 比较因两侧时区可能不同。
_COLLECT_TYPE_BACKFILL_SQL = """
UPDATE subjects
   SET collect_type = (
       SELECT c.collect_type FROM inprogress_cache c
        WHERE c.bangumi_id = subjects.bangumi_id)
 WHERE EXISTS (
       SELECT 1 FROM inprogress_cache c
        WHERE c.bangumi_id = subjects.bangumi_id
          -- 「本地显式设过 且 服务端那份比它还旧」→ 不覆盖；其余都覆盖
          AND NOT (COALESCE(c.local_at, '') <> ''
                   AND datetime(c.collection_updated_at) IS NOT NULL
                   AND datetime(c.collection_updated_at) < datetime(c.local_at)))
"""

#: 已匹配但不在收藏缓存里的条目 → 本地状态清为未知。
#: 只用于同步路径（缓存是刚拉的全量）；不可用于启动对齐，旧缓存会误清新状态。
_COLLECT_TYPE_CLEAR_STALE_SQL = """
UPDATE subjects
   SET collect_type = 0
 WHERE bangumi_id IS NOT NULL
   AND COALESCE(collect_type, 0) != 0
   AND bangumi_id NOT IN (SELECT bangumi_id FROM inprogress_cache)
"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS subjects (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    bangumi_id   INTEGER UNIQUE,
    name         TEXT,
    name_cn      TEXT,
    cover_url    TEXT,
    cover_path   TEXT,
    total_eps    INTEGER,
    folder_path  TEXT,
    series_name  TEXT,                       -- 所属系列（聚合展示用）
    aliases      TEXT,                       -- infobox 别名，换行分隔
    studio       TEXT,                       -- 动画制作公司（规范名，见 bangumi_api.STUDIO_ALIASES）
    ep_align     TEXT,                       -- 集数对应方式：''=按号 / 'order'=按顺序（可能不准）
    collect_type INTEGER,                    -- 收藏状态：0/NULL=未知，1想看 2看过 3在看 4搁置 5抛弃
    match_state  TEXT DEFAULT 'auto',        -- auto / manual / pending
    updated_at   TEXT,
    score        REAL,                       -- Bangumi 评分 0~10
    air_date     TEXT,                       -- 首播日期 YYYY-MM-DD
    rank         INTEGER                     -- 站内排名，越小越好；0/NULL=未排名
);

CREATE TABLE IF NOT EXISTS episodes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id     INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    bangumi_ep_id  INTEGER,
    ep_index       REAL,
    title          TEXT,
    file_path      TEXT UNIQUE,
    watched        INTEGER DEFAULT 0,
    watch_progress REAL DEFAULT 0,
    watched_at     TEXT,
    ep_label       TEXT                      -- 非正片的显示标签（SP01/OVA01/NCOP3…）
);

CREATE INDEX IF NOT EXISTS idx_episodes_subject ON episodes(subject_id);

CREATE TABLE IF NOT EXISTS watch_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_id INTEGER,
    progress   REAL,
    created_at TEXT
);

-- 收藏缓存（离线降级 / 首屏秒开）。
-- 命名遗留：仍叫 inprogress，语义已是「看过」（collect_type=2）。
CREATE TABLE IF NOT EXISTS inprogress_cache (
    bangumi_id   INTEGER PRIMARY KEY,
    name         TEXT,
    name_cn      TEXT,
    cover_url    TEXT,
    ep_status    INTEGER,
    total_eps    INTEGER,
    collect_type INTEGER,
    updated_at   TEXT,   -- 本次拉取时刻（缓存新鲜度）
    collection_updated_at TEXT, -- Bangumi 收藏修改时间（最近 N 部排序用）
    local_at     TEXT    -- 本地显式设置状态的时刻；仅 set_subject_collect_type 写，
                         -- 整表同步保留；NULL=本地从未改过
);

-- Bangumi 集级观看记录（「动态」页时间线数据源）。
-- 来源 GET /v0/users/-/collections/{subject_id}/episodes；每部一次请求，按需增量同步。
CREATE TABLE IF NOT EXISTS watched_episodes (
    bangumi_ep_id INTEGER PRIMARY KEY,   -- Bangumi 的 episode id
    subject_id    INTEGER,               -- 本地 subjects.id（可为空）
    bangumi_id    INTEGER,               -- Bangumi 条目 id
    subject_name  TEXT,                  -- 冗余名字，避免 JOIN 失败丢显示
    ep_index      REAL,                  -- 集序号（sort）
    ep_name       TEXT,                  -- 集标题
    watched_at    TEXT                   -- 标记「看过」的时间（ISO）
);

CREATE INDEX IF NOT EXISTS idx_watched_ep_time
    ON watched_episodes(watched_at DESC);
CREATE INDEX IF NOT EXISTS idx_watched_ep_subject
    ON watched_episodes(bangumi_id);

-- 集级记录的同步水位（每条目一行，决定下次重拉哪几部）。
-- 独立建表因缓存会整表重建；只在请求成功时写入，0 行也是终态避免重拉。
-- collection_updated_at 存原始字段（不能用兜底值，否则每次刷新都变）。
CREATE TABLE IF NOT EXISTS ep_sync_state (
    bangumi_id            INTEGER PRIMARY KEY,
    collection_updated_at TEXT,     -- 同步时刻缓存里的原始收藏修改时间
    ep_status             INTEGER,  -- 同步时刻的 ep_status（看到第几话）
    ep_rows               INTEGER,  -- 本次写入行数（仅诊断）
    synced_at             TEXT      -- 同步时刻（本地 ISO）
);

-- RSS 订阅源。
-- local_subject_id 是本地权威绑定（未匹配 Bangumi 的条目也能绑）；
-- bangumi_id 仅冗余，供 rss_matcher 按其判新对齐。
CREATE TABLE IF NOT EXISTS rss_sources (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT,
    url              TEXT UNIQUE,
    local_subject_id INTEGER,                -- 本地 subjects.id（权威绑定）
    bangumi_id       INTEGER,                -- 冗余：Bangumi 条目 ID（可为空）
    enabled          INTEGER DEFAULT 1,
    rule             TEXT DEFAULT 'new_only',
    must_include     TEXT DEFAULT '',         -- 标题必须全部命中（逗号/换行分隔）
    must_exclude     TEXT DEFAULT '',         -- 标题任一命中即跳过
    downloader_saved INTEGER DEFAULT 0,       -- 1=已保存下载器设置；0 时只记录不下发
    save_subject_id  INTEGER,                 -- 保存到该本地条目目录（NULL=用 qB 全局设置）
    last_poll_at     TEXT,
    last_error       TEXT,
    created_at       TEXT
);

-- 下载记录（判新第三层 + 状态回查）。
-- last_error 落库失败原因，供界面逐条显示与事后追溯。
CREATE TABLE IF NOT EXISTS download_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id     INTEGER REFERENCES rss_sources(id) ON DELETE CASCADE,
    subject_id    INTEGER,
    ep_index      REAL,
    torrent_title TEXT,
    magnet        TEXT,
    torrent_hash  TEXT,
    status        TEXT DEFAULT 'pending',
    last_error    TEXT,                      -- 失败原因（成功时为空串）
    scanned_at    TEXT,                      -- 下完自动扫描时刻（NULL=还没扫）
    created_at    TEXT,
    updated_at    TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_download_source_ep
    ON download_history(source_id, ep_index);
CREATE INDEX IF NOT EXISTS idx_download_hash ON download_history(torrent_hash);

-- 条目标签（详情页展示 + 用户编辑）。
-- api=接口前 10 个 tag（pos 为接口原始顺序）；user=用户添加。
-- api tag 删除仅置 deleted=1（可恢复），user tag 删除即物理删除。
CREATE TABLE IF NOT EXISTS subject_tags (
    subject_id INTEGER NOT NULL,
    name       TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'api',
    pos        INTEGER NOT NULL DEFAULT 0,   -- api 按接口顺序(0~9)，user 从 100 起
    deleted    INTEGER NOT NULL DEFAULT 0,   -- 1=用户已删除（仅 api tag 使用）
    PRIMARY KEY (subject_id, name)
);
CREATE INDEX IF NOT EXISTS idx_subject_tags_subject
    ON subject_tags(subject_id);
"""


@dataclass
class Subject:
    id: int
    bangumi_id: Optional[int]
    name: str
    name_cn: str
    cover_url: str
    cover_path: str
    total_eps: int
    folder_path: str
    series_name: str
    aliases: str
    studio: str
    match_state: str
    updated_at: str
    ep_align: str = ""                       # ''=按号 / 'order'=按顺序配对
    collect_type: int = 0                    # 0/NULL=未知，1想看 2看过 3在看 4搁置 5抛弃
    score: Optional[float] = None            # Bangumi 评分 0~10；None 排序排最后
    air_date: Optional[str] = None           # 首播日期 YYYY-MM-DD；空/None 排最后
    rank: Optional[int] = None               # 站内排名，越小越好；None/0 排最后


@dataclass
class Episode:
    id: int
    subject_id: int
    bangumi_ep_id: int
    ep_index: float
    title: str
    file_path: str
    watched: bool
    watch_progress: float
    watched_at: str
    ep_label: str = ""                       # 非正片显示标签（SP01/OVA01…）；正片为空串


@dataclass
class TimelineEntry:
    """动态时间线条目（episodes JOIN subjects）。"""

    episode_id: int
    subject_id: int
    subject_name: str
    ep_index: float
    ep_title: str
    watched_at: str


@dataclass
class InProgressItem:
    """收藏缓存条目（命名遗留，语义见 inprogress_cache 表）。"""

    bangumi_id: int
    name: str
    name_cn: str
    cover_url: str
    ep_status: int
    total_eps: int
    collect_type: int
    updated_at: str
    collection_updated_at: Optional[str] = None  # Bangumi 收藏修改时间（最近 N 部排序）
    local_at: Optional[str] = None               # 本地显式设置状态时刻，仅用于新旧判定
    local_subject_id: Optional[int] = None       # 运行时填充，不落库


@dataclass
class EpSyncState:
    """某条目集级记录的同步水位快照。"""

    bangumi_id: int
    collection_updated_at: str
    ep_status: int
    ep_rows: int
    synced_at: str


@dataclass
class RssSource:
    """RSS 订阅源；local_subject_id 为本地权威绑定，bangumi_id 仅冗余。"""

    id: int
    name: str
    url: str
    local_subject_id: Optional[int] = None
    bangumi_id: Optional[int] = None
    enabled: bool = True
    rule: str = "new_only"
    must_include: str = ""                    # 标题过滤，空串=不过滤
    must_exclude: str = ""
    save_subject_id: Optional[int] = None     # None=用 qB 全局设置
    downloader_saved: bool = False            # 未保存下载器设置时只记录不下发
    last_poll_at: str = ""
    last_error: str = ""
    created_at: str = ""


@dataclass
class DownloadRecord:
    """下载记录；last_error 为失败原因（成功时为空串）。"""

    id: int
    source_id: int
    subject_id: Optional[int]
    ep_index: float
    torrent_title: str
    magnet: str
    torrent_hash: str
    status: str
    scanned_at: Optional[str] = None          # 下载完成后自动扫描时刻（NULL=还没扫过）
    created_at: str = ""
    updated_at: str = ""
    last_error: str = ""


def _now() -> str:
    """返回带本地时区偏移的 ISO 时间字符串。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Database:
    """SQLite 仓储。线程安全。"""

    def __init__(self, path: Path | None = None) -> None:
        """打开数据库并完成建表与增量迁移。"""
        self.path = path or database_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._lock = threading.Lock()
        self._init_schema()

    # ---------- schema ----------
    def _init_schema(self) -> None:
        """执行建表脚本、跑增量迁移并写回 schema_version。"""
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA_SQL)  # 全部 IF NOT EXISTS，旧库增量补齐
            cur = self._conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            )
            row = cur.fetchone()
            old = int(row["value"]) if row and str(row["value"]).isdigit() else 0
            self._migrate(old)
            if old != SCHEMA_VERSION:
                log.info("schema 版本 %s → %s", old, SCHEMA_VERSION)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def _migrate(self, old_version: int) -> None:
        """逐项自查列后补齐，只做加法迁移；版本号错乱也能自愈。

        old_version 仅用于快路径判断与日志。
        """
        # 列集合统一在开头取好并复用，避免某步引用未定义的变量。
        rss_cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(rss_sources)")
        }
        dl_cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(download_history)")
        }

        # subjects.series_name（聚合展示用）
        cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(subjects)")
        }
        if "series_name" not in cols:
            log.info("迁移：subjects 增加 series_name 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN series_name TEXT")
        # bangumi_id 允许为空（pending 条目无 ID）；SQLite 无法改列约束，旧库保持原样。
        # inprogress_cache.collection_updated_at：旧库为 NULL，下次拉取补齐，此前排序回落。
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(inprogress_cache)")
        }
        if "collection_updated_at" not in cols:
            log.info("迁移：inprogress_cache 增加 collection_updated_at 列")
            self._conn.execute(
                "ALTER TABLE inprogress_cache"
                " ADD COLUMN collection_updated_at TEXT"
            )
        # infobox 别名（换行分隔）；旧库为 NULL，重扫后才有。
        cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(subjects)")
        }
        if "aliases" not in cols:
            log.info("迁移：subjects 增加 aliases 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN aliases TEXT")
        # 动画制作公司（规范名）；旧库为 NULL，重扫或进详情页可补。
        if "studio" not in cols:
            log.info("迁移：subjects 增加 studio 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN studio TEXT")
        # 'order'=集数按顺序与官方配对（不可靠，详情页会提示）；NULL 与 '' 同义。
        if "ep_align" not in cols:
            log.info("迁移：subjects 增加 ep_align 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN ep_align TEXT")
        # 标题过滤与保存目录：空串/NULL 保持旧行为（不过滤 / 用 qB 全局路径）。
        if "must_include" not in rss_cols:
            log.info("迁移：rss_sources 增加 must_include 列")
            self._conn.execute(
                "ALTER TABLE rss_sources ADD COLUMN must_include TEXT DEFAULT ''")
        if "must_exclude" not in rss_cols:
            log.info("迁移：rss_sources 增加 must_exclude 列")
            self._conn.execute(
                "ALTER TABLE rss_sources ADD COLUMN must_exclude TEXT DEFAULT ''")
        if "save_subject_id" not in rss_cols:
            log.info("迁移：rss_sources 增加 save_subject_id 列")
            self._conn.execute(
                "ALTER TABLE rss_sources ADD COLUMN save_subject_id INTEGER")
        # 老订阅回填为 1（已启用），避免升级后已正常下载的订阅突然停掉。
        if "downloader_saved" not in rss_cols:
            log.info("迁移：rss_sources 增加 downloader_saved 列（老订阅视为已启用）")
            self._conn.execute(
                "ALTER TABLE rss_sources ADD COLUMN downloader_saved INTEGER DEFAULT 0")
            self._conn.execute("UPDATE rss_sources SET downloader_saved=1")
        # 失败原因落库，供界面逐条显示（原先只在内存里，界面只有计数）。
        if "last_error" not in dl_cols:
            log.info("迁移：download_history 增加 last_error 列")
            self._conn.execute(
                "ALTER TABLE download_history ADD COLUMN last_error TEXT")
        # 订阅绑定改为本地主键（未匹配 Bangumi 的条目也能绑）；老库按
        # bangumi_id 反查回填。ALTER ADD COLUMN 落在表尾，读取不依赖列序。
        if "local_subject_id" not in rss_cols:
            log.info("迁移：rss_sources 增加 local_subject_id 列")
            self._conn.execute(
                "ALTER TABLE rss_sources ADD COLUMN local_subject_id INTEGER")
            self._conn.execute(
                """
                UPDATE rss_sources SET local_subject_id = (
                    SELECT s.id FROM subjects s
                    WHERE s.bangumi_id = rss_sources.bangumi_id
                    LIMIT 1
                )
                WHERE bangumi_id IS NOT NULL
                """
            )
        # 收藏状态快照（0/NULL=未知），详情页状态选择器的本地来源；
        # 缓存表只含已收藏条目且会被整表刷新，故需独立一列。
        if "collect_type" not in cols:
            log.info("迁移：subjects 增加 collect_type 列")
            self._conn.execute(
                "ALTER TABLE subjects ADD COLUMN collect_type INTEGER")
        # 旧库回填一次 collect_type（海报墙状态筛选依赖它）；之后由同步维护。
        if old_version < 10:
            # 迁移时 local_at 尚未出现（全 NULL），一律按旧缓存回填。
            cur = self._conn.execute(_COLLECT_TYPE_BACKFILL_SQL)
            if cur.rowcount:
                log.info("迁移：按收藏缓存回填了 %s 个条目的收藏状态",
                         cur.rowcount)
        # 非正片显示标签（ep_index 只排序，ep_label 负责显示）；旧库 NULL 时回落数值。
        ep_cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(episodes)")
        }
        if "ep_label" not in ep_cols:
            log.info("迁移：episodes 增加 ep_label 列")
            self._conn.execute("ALTER TABLE episodes ADD COLUMN ep_label TEXT")

        # 下载完成自动扫描的持久标记（内存 set 重启即失，会每次启动重扫）；NULL=未扫。
        dl_cols = {
            r["name"] for r in self._conn.execute(
                "PRAGMA table_info(download_history)")
        }
        if "scanned_at" not in dl_cols:
            log.info("迁移：download_history 增加 scanned_at 列")
            self._conn.execute(
                "ALTER TABLE download_history ADD COLUMN scanned_at TEXT")

        # 本地显式设置状态的时刻（仅本地写入），供回填 SQL 判断谁更新；
        # 否则同步会拿旧缓存盖掉刚写入的「看过」。
        cache_cols = {
            r["name"] for r in self._conn.execute(
                "PRAGMA table_info(inprogress_cache)")
        }
        if "local_at" not in cache_cols:
            log.info("迁移：inprogress_cache 增加 local_at 列")
            self._conn.execute(
                "ALTER TABLE inprogress_cache ADD COLUMN local_at TEXT")

        # 海报墙排序用，取自扫描时的搜索响应；旧库为 NULL，重扫补齐。
        subj_cols = {
            r["name"] for r in self._conn.execute(
                "PRAGMA table_info(subjects)")
        }
        if "score" not in subj_cols:
            log.info("迁移：subjects 增加 score 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN score REAL")
        if "air_date" not in subj_cols:
            log.info("迁移：subjects 增加 air_date 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN air_date TEXT")

        # 站内唯一名次，按评分排序的主依据（score 同分多）；旧库 NULL，重扫补齐。
        if "rank" not in subj_cols:
            log.info("迁移：subjects 增加 rank 列")
            self._conn.execute("ALTER TABLE subjects ADD COLUMN rank INTEGER")



    def close(self) -> None:
        """关闭数据库连接。"""
        with self._lock:
            self._conn.close()

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        """在锁内开启事务并在结束时提交，异常时回滚。"""
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    # ---------- subjects ----------
    def upsert_subject(self, **fields: Any) -> int:
        """写入/更新已匹配条目并返回本地主键；同目录未匹配行就地升级。

        不按 bangumi_id 另插新行，避免同一目录出现两张卡、集数分裂。
        """
        bangumi_id = fields.get("bangumi_id")
        if not bangumi_id:
            raise ValueError("bangumi_id 必填")
        fields.setdefault("updated_at", _now())
        cols = list(fields.keys())
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "bangumi_id")
        sql = (
            f"INSERT INTO subjects ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(bangumi_id) DO UPDATE SET {updates}"
        )
        with self._cursor() as cur:
            cur.execute("SELECT id FROM subjects WHERE bangumi_id=?", (bangumi_id,))
            if cur.fetchone() is None:
                folder = fields.get("folder_path") or ""
                if folder:
                    cur.execute(
                        "SELECT id FROM subjects WHERE folder_path=?"
                        " AND bangumi_id IS NULL ORDER BY id LIMIT 1",
                        (folder,),
                    )
                    row = cur.fetchone()
                    if row is not None:
                        sets = ",".join(f"{c}=?" for c in cols)
                        cur.execute(
                            f"UPDATE subjects SET {sets} WHERE id=?",
                            [fields[c] for c in cols] + [int(row["id"])],
                        )
                        return int(row["id"])
            cur.execute(sql, [fields[c] for c in cols])
            cur.execute("SELECT id FROM subjects WHERE bangumi_id=?", (bangumi_id,))
            return int(cur.fetchone()["id"])

    def list_subjects(self) -> list[Subject]:
        """列出全部条目。"""
        with self._cursor() as cur:
            cur.execute("SELECT * FROM subjects ORDER BY name_cn, name")
            return [Subject(**dict(r)) for r in cur.fetchall()]

    def get_subject(self, subject_id: int) -> Optional[Subject]:
        """按本地主键取条目，不存在返回 None。"""
        with self._cursor() as cur:
            cur.execute("SELECT * FROM subjects WHERE id=?", (subject_id,))
            row = cur.fetchone()
            return Subject(**dict(row)) if row else None

    def set_cover_path(self, subject_id: int, cover_path: str) -> None:
        """更新封面本地路径。"""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subjects SET cover_path=?, updated_at=? WHERE id=?",
                (cover_path, _now(), subject_id),
            )

    def update_rss_subject_folder(self, subject_id: int, folder_path: str) -> None:
        """把 RSS 下载时算出的目录补记到条目的 folder_path。

        「从订阅源新建」的条目没有目录，不补记则重新扫描会被拒绝；只更新目录与时间。
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subjects SET folder_path=?, updated_at=? WHERE id=?",
                (str(folder_path), _now(), int(subject_id)),
            )

    def set_subject_ep_align(self, subject_id: int, by_order: bool) -> None:
        """标记集数是按号还是按顺序对应（详情页警示用）；每次扫描重写。"""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subjects SET ep_align=? WHERE id=?",
                ("order" if by_order else "", subject_id),
            )

    def subject_collect_types(self) -> dict[int, int]:
        """`bangumi_id → 本地收藏状态`，仅含有 bangumi_id 且非 NULL 的条目。

        本地快照比缓存新，供「在看」列表即时过滤；0 的含义是「未知」。
        """
        with self._cursor() as cur:
            rows = cur.execute(
                """
                SELECT bangumi_id, collect_type FROM subjects
                 WHERE bangumi_id IS NOT NULL AND collect_type IS NOT NULL
                """
            ).fetchall()
        return {int(r["bangumi_id"]): int(r["collect_type"] or 0)
                for r in rows if r["bangumi_id"]}

    def subjects_by_collect_type(self, collect_type: int) -> list[Subject]:
        """本地收藏状态等于该值的条目（按 id 排序）。

        用于补齐未连 Bangumi 的番；去重由调用方按 bangumi_id 完成。
        """
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT * FROM subjects WHERE collect_type=? ORDER BY id",
                (int(collect_type),),
            ).fetchall()
        return [Subject(**dict(r)) for r in rows]

    def collect_types_by_subject_id(self) -> dict[int, int]:
        """`本地主键 → 收藏状态`（全部条目，0=未知）。

        数据源是本地快照；供海报墙按状态筛选，变化时由调用方通知 QML。
        """
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT id, collect_type FROM subjects"
            ).fetchall()
        return {int(r["id"]): int(r["collect_type"] or 0) for r in rows}

    def cached_collect_type(self, bangumi_id: int) -> int:
        """从收藏缓存取该条目状态；0 表示「不知道」（表里没有这一行）。

        0 可能是未收藏也可能从未同步，调用方须回退网络回查。
        """
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT collect_type FROM inprogress_cache WHERE bangumi_id=?",
                (int(bangumi_id),),
            ).fetchone()
        if row is None:
            return 0
        ctype = int(row["collect_type"] or 0)
        # 只认 1~5；NULL 等非法值按「不知道」返回 0，不能套用列表的「看过」兜底。
        return ctype if 1 <= ctype <= 5 else 0

    def set_subject_collect_type(self, subject_id: int, collect_type: int,
                                 local_change: bool = True) -> None:
        """写入该条目的收藏状态快照，并同步收藏缓存里对应行。

        Args:
            local_change: True=本地显式设置（更新 local_at）；抄写远端或缓存值时传 False。
        """
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subjects SET collect_type=? WHERE id=?",
                (int(collect_type or 0), subject_id),
            )
            # 缓存表主键是 bangumi_id，经 subjects 反查；local_at 只在这里写，
            # 整表同步会原样保留（见 _COLLECT_TYPE_BACKFILL_SQL）。
            if local_change:
                cur.execute(
                    """UPDATE inprogress_cache
                          SET collect_type=?, local_at=?
                        WHERE bangumi_id = (
                            SELECT bangumi_id FROM subjects
                             WHERE id=? AND bangumi_id IS NOT NULL
                        )""",
                    (int(collect_type or 0), _now(), int(subject_id)),
                )
            else:
                # 抄写路径不盖 local_at，否则防线会误判为用户修改。
                cur.execute(
                    """UPDATE inprogress_cache
                          SET collect_type=?
                        WHERE bangumi_id = (
                            SELECT bangumi_id FROM subjects
                             WHERE id=? AND bangumi_id IS NOT NULL
                        )""",
                    (int(collect_type or 0), int(subject_id)),
                )

    # ---------- 条目别名 ----------
    #
    # 别名存为换行分隔的纯文本（JSON 需转义且要兜脏数据）；
    # 别名本身不含换行，\n 是安全定界符。
    @staticmethod
    def aliases_to_text(aliases: list[str]) -> str:
        """别名列表 → 存储文本（换行分隔，去掉空项与重复）。"""
        out: list[str] = []
        seen: set[str] = set()
        for a in aliases or []:
            name = str(a).strip().replace("\n", " ").replace("\r", " ")
            if not name or name in seen:
                continue
            seen.add(name)
            out.append(name)
        return "\n".join(out)

    @staticmethod
    def aliases_from_text(text: str) -> list[str]:
        """存储文本 → 别名列表。空/None 安全。"""
        if not text:
            return []
        return [t.strip() for t in str(text).split("\n") if t.strip()]

    @staticmethod
    def aliases_from_subject(subj: dict) -> str:
        """从 Bangumi subject 响应提取别名并转成存储文本。"""
        from app.core.bangumi_api import extract_aliases
        return Database.aliases_to_text(extract_aliases(subj))

    # ---------- 制作公司 ----------
    def set_subject_studio(self, subject_id: int, studio: str) -> None:
        """写入动画制作公司（详情页补拉时用；空串不覆盖已有值）。"""
        if not (studio or "").strip():
            return
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subjects SET studio=?, updated_at=? WHERE id=?",
                (studio.strip(), _now(), subject_id),
            )

    # ---------- 条目标签 ----------
    @staticmethod
    def tags_from_subject(subj: dict) -> list[tuple[str, int]]:
        """从 Bangumi subject 响应提取前 10 个 tag（接口已按人数降序）。"""
        out: list[tuple[str, int]] = []
        for i, t in enumerate(subj.get("tags") or []):
            name = (t.get("name") or "").strip()
            if name:
                out.append((name, i))
            if len(out) >= 10:
                break
        return out

    def replace_subject_tags(self, subject_id: int, tags: list[tuple[str, int]]) -> None:
        """写入接口前 10 个 tag（source='api'）；保留同名 api tag 的 deleted 标记。"""
        with self._cursor() as cur:
            old = {
                r["name"]: r["deleted"]
                for r in cur.execute(
                    "SELECT name, deleted FROM subject_tags"
                    " WHERE subject_id=? AND source='api'",
                    (subject_id,),
                )
            }
            cur.execute(
                "DELETE FROM subject_tags WHERE subject_id=? AND source='api'",
                (subject_id,),
            )
            cur.executemany(
                "INSERT OR REPLACE INTO subject_tags"
                " (subject_id, name, source, pos, deleted) VALUES (?,?,'api',?,?)",
                [(subject_id, name, pos, old.get(name, 0)) for name, pos in tags],
            )

    def list_subject_tags(self, subject_id: int) -> list[dict]:
        """该条目的全部 tag，展示顺序：接口 tag 按原始顺序在前，用户 tag 在后。"""
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT name, source, pos, deleted FROM subject_tags"
                " WHERE subject_id=?"
                " ORDER BY (source='user'), pos, name",
                (subject_id,),
            ).fetchall()
        return [
            {
                "name": r["name"],
                "isApi": r["source"] == "api",
                "deleted": bool(r["deleted"]),
            }
            for r in rows
        ]

    def all_subject_tags(self) -> dict[int, list[str]]:
        """全库未删除的 tag：`{subject_id: [名字, ...]}`，一次查完。"""
        with self._cursor() as cur:
            rows = cur.execute(
                "SELECT subject_id, name FROM subject_tags"
                " WHERE deleted=0"
                " ORDER BY (source='user'), pos, name",
            ).fetchall()
        out: dict[int, list[str]] = {}
        for r in rows:
            out.setdefault(int(r["subject_id"]), []).append(r["name"])
        return out

    def has_subject_tags(self, subject_id: int) -> bool:
        """该条目是否已有任意 tag。"""
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT 1 FROM subject_tags WHERE subject_id=? LIMIT 1",
                (subject_id,),
            ).fetchone()
            return row is not None

    def save_edited_tags(
        self,
        subject_id: int,
        api_states: list[dict],
        user_names: list[str],
    ) -> None:
        """保存详情页 tag 编辑：更新 api tag 删除标记、整体替换 user tag。

        Args:
            api_states: [{"name": str, "deleted": bool}]，只改删除标记。
            user_names: 用户 tag 最终名单。
        """
        with self._cursor() as cur:
            for st in api_states:
                name = (st.get("name") or "").strip()
                if not name:
                    continue
                cur.execute(
                    "UPDATE subject_tags SET deleted=?"
                    " WHERE subject_id=? AND name=? AND source='api'",
                    (1 if st.get("deleted") else 0, subject_id, name),
                )
            cur.execute(
                "DELETE FROM subject_tags WHERE subject_id=? AND source='user'",
                (subject_id,),
            )
            cur.executemany(
                "INSERT OR REPLACE INTO subject_tags"
                " (subject_id, name, source, pos, deleted) VALUES (?,?,'user',?,0)",
                [(subject_id, n, 100 + i) for i, n in enumerate(user_names)],
            )

    # ---------- episodes ----------
    def upsert_episode(self, **fields: Any) -> int:
        """写入/更新单集并返回主键（file_path 唯一）。"""
        file_path = fields.get("file_path")
        if not file_path:
            raise ValueError("file_path 必填")
        cols = list(fields.keys())
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "file_path")
        sql = (
            f"INSERT INTO episodes ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(file_path) DO UPDATE SET {updates}"
        )
        with self._cursor() as cur:
            cur.execute(sql, [fields[c] for c in cols])
            cur.execute("SELECT id FROM episodes WHERE file_path=?", (file_path,))
            return int(cur.fetchone()["id"])

    def list_episodes(self, subject_id: int) -> list[Episode]:
        """列出该条目的集数，按序号排序。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM episodes WHERE subject_id=? ORDER BY ep_index, file_path",
                (subject_id,),
            )
            return [Episode(**dict(r)) for r in cur.fetchall()]

    def get_episode(self, episode_id: int) -> Optional[Episode]:
        """按主键取单集（供进度监控现查最新状态）。"""
        with self._cursor() as cur:
            cur.execute("SELECT * FROM episodes WHERE id=?", (episode_id,))
            row = cur.fetchone()
            return Episode(**dict(row)) if row else None

    def find_episode_by_path(self, file_path: str) -> Optional[Episode]:
        """按文件路径取单集。"""
        with self._cursor() as cur:
            cur.execute("SELECT * FROM episodes WHERE file_path=?", (file_path,))
            row = cur.fetchone()
            return Episode(**dict(row)) if row else None

    def update_progress(self, episode_id: int, progress: float) -> None:
        """更新播放进度并记一条 watch_log。"""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE episodes SET watch_progress=? WHERE id=?",
                (float(progress), episode_id),
            )
            cur.execute(
                "INSERT INTO watch_log(episode_id, progress, created_at) VALUES(?,?,?)",
                (episode_id, float(progress), _now()),
            )

    def update_episode_title(
        self,
        episode_id: int,
        title: str,
        bangumi_ep_id: Optional[int] = None,
    ) -> None:
        """更新集标题与 Bangumi 集 ID（手动匹配后回填，不改本地文件）。"""
        with self._cursor() as cur:
            if bangumi_ep_id is not None:
                cur.execute(
                    "UPDATE episodes SET title=?, bangumi_ep_id=? WHERE id=?",
                    (title, bangumi_ep_id, episode_id),
                )
            else:
                cur.execute(
                    "UPDATE episodes SET title=? WHERE id=?",
                    (title, episode_id),
                )

    def mark_watched(self, episode_id: int) -> None:
        """标记该集已看完（进度置 1）。"""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE episodes SET watched=1, watched_at=?, watch_progress=1.0 WHERE id=?",
                (_now(), episode_id),
            )

    # ---------- 动态时间线 ----------
    def list_watched_timeline(self, limit: int = 200) -> list[TimelineEntry]:
        """按 watched_at 倒序列出已看集数（JOIN subjects 取动漫名）。"""
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT e.id         AS episode_id,
                       e.ep_index   AS ep_index,
                       e.title      AS ep_title,
                       e.watched_at AS watched_at,
                       s.id         AS subject_id,
                       COALESCE(NULLIF(s.name_cn, ''), s.name) AS subject_name
                FROM episodes e
                JOIN subjects s ON s.id = e.subject_id
                WHERE e.watched = 1 AND e.watched_at IS NOT NULL
                ORDER BY e.watched_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [TimelineEntry(**dict(r)) for r in cur.fetchall()]

    def clear_subject_episodes(self, subject_id: int) -> None:
        """删除该条目的全部集数记录。"""
        with self._cursor() as cur:
            cur.execute("DELETE FROM episodes WHERE subject_id=?", (subject_id,))

    def prune_episodes(self, subject_id: int, keep_ids: set[int]) -> int:
        """删除该条目下不在 keep_ids 里的集数行，返回删除条数。

        keep_ids 为空时直接返回 0，避免误删全部数据。
        """
        if not keep_ids:
            return 0
        marks = ",".join("?" for _ in keep_ids)
        with self._cursor() as cur:
            cur.execute(
                f"DELETE FROM episodes WHERE subject_id=? AND id NOT IN ({marks})",
                [subject_id, *keep_ids],
            )
            return int(cur.rowcount)

    def list_subjects_missing_ep_meta(self) -> list[int]:
        """有 Bangumi 条目但正片集缺 bangumi_ep_id 的 subject_id 列表。"""
        with self._cursor() as cur:
            rows = cur.execute(
                """
                SELECT DISTINCT s.id
                FROM subjects s
                JOIN episodes e ON e.subject_id = s.id
                WHERE s.bangumi_id IS NOT NULL AND s.bangumi_id > 0
                  AND COALESCE(e.ep_label, '') = ''
                  AND e.bangumi_ep_id IS NULL
                  AND e.ep_index IS NOT NULL
                  AND e.ep_index > 0
                  AND e.ep_index = CAST(e.ep_index AS INTEGER)
                ORDER BY s.id
                """
            ).fetchall()
            return [int(r["id"]) for r in rows]

    def find_subject_by_bangumi_id(self, bangumi_id: int) -> Optional[int]:
        """按 Bangumi ID 查本地 subject 主键。"""
        with self._cursor() as cur:
            cur.execute("SELECT id FROM subjects WHERE bangumi_id=?", (bangumi_id,))
            row = cur.fetchone()
            return int(row["id"]) if row else None

    # ---------- 匹配状态与手动匹配 ----------
    def find_subject_by_folder(self, folder_path: str) -> Optional[Subject]:
        """按目录路径取条目。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM subjects WHERE folder_path=? ORDER BY id LIMIT 1",
                (folder_path,),
            )
            row = cur.fetchone()
            return Subject(**dict(row)) if row else None

    def count_subjects_by_folder(self, folder_path: str) -> int:
        """该目录被几个条目引用，供「按目录认条目」判唯一命中。"""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM subjects WHERE folder_path=?",
                        (folder_path,))
            return int(cur.fetchone()["n"])

    def list_episodes_by_index(self, ep_index: float) -> list[tuple[int, str]]:
        """返回集号相同的本地集：`[(subject_id, file_path), ...]`，供下载记录反查归属。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT subject_id, file_path FROM episodes"
                " WHERE ep_index = ? AND file_path IS NOT NULL AND file_path <> ''",
                (float(ep_index),),
            )
            return [(int(r["subject_id"]), str(r["file_path"]))
                    for r in cur.fetchall()]

    def find_manual_subject_by_folder(self, folder_path: str) -> Optional[Subject]:
        """查该目录下手动指定过 Bangumi 条目的记录（重扫时保护）。

        排除 bangumi_id 为空的行，否则纯本地条目会挡住后续重新扫描。
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM subjects WHERE folder_path=? AND match_state='manual'"
                " AND bangumi_id IS NOT NULL ORDER BY id LIMIT 1",
                (folder_path,),
            )
            row = cur.fetchone()
            return Subject(**dict(row)) if row else None

    def upsert_pending_subject(
        self,
        folder_path: str,
        display_name: str,
        series_name: str = "",
    ) -> int:
        """写入/复用待手动确认条目（无 bangumi_id），按 folder_path 判重。"""
        existing = self.find_subject_by_folder(folder_path)
        if existing is not None:
            # 已是 manual 的不动；auto/pending 更新展示名与状态
            if existing.match_state != "manual":
                with self._cursor() as cur:
                    cur.execute(
                        "UPDATE subjects SET name=?, name_cn=?, series_name=?,"
                        " match_state='pending', updated_at=? WHERE id=?",
                        (display_name, display_name, series_name, _now(), existing.id),
                    )
            return existing.id

        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO subjects
                    (bangumi_id, name, name_cn, cover_url, cover_path, total_eps,
                     folder_path, series_name, match_state, updated_at)
                VALUES (NULL,?,?,?,?,?,?,?,'pending',?)
                """,
                (display_name, display_name, "", "", 0,
                 folder_path, series_name, _now()),
            )
            return int(cur.lastrowid)

    def upsert_local_subject(
        self,
        folder_path: str,
        display_name: str,
        series_name: str = "",
        total_eps: int = 0,
    ) -> int:
        """写入/复用纯本地条目（无 bangumi_id、match_state='manual'）。

        未匹配必须写 NULL 并按 folder_path 判重：bangumi_id 有 UNIQUE 约束。
        """
        existing = self.find_subject_by_folder(folder_path)
        if existing is not None:
            # 已有手动指定条目不覆盖；auto/pending 升级为 manual。
            if existing.match_state != "manual" or not existing.bangumi_id:
                with self._cursor() as cur:
                    cur.execute(
                        "UPDATE subjects SET name=?, name_cn=?, series_name=?,"
                        " total_eps=?, match_state='manual', updated_at=?"
                        " WHERE id=?",
                        (display_name, display_name, series_name, total_eps,
                         _now(), existing.id),
                    )
            return existing.id

        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO subjects
                    (bangumi_id, name, name_cn, cover_url, cover_path, total_eps,
                     folder_path, series_name, match_state, updated_at)
                VALUES (NULL,?,?,?,?,?,?,?,'manual',?)
                """,
                (display_name, display_name, "", "", total_eps,
                 folder_path, series_name, _now()),
            )
            return int(cur.lastrowid)

    def set_manual_match(
        self,
        subject_id: int,
        bangumi_id: int,
        name: str,
        name_cn: str,
        cover_url: str = "",
        cover_path: str = "",
        total_eps: int = 0,
        aliases: str = "",
        studio: str = "",
        score: Optional[float] = None,
        air_date: str = "",
        rank: Optional[int] = None,
    ) -> None:
        """手动指定 Bangumi 条目（match_state='manual'）；空值参数保留原值。"""
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE subjects SET
                    bangumi_id=?, name=?, name_cn=?, cover_url=?, cover_path=?,
                    total_eps=?, aliases=COALESCE(NULLIF(?, ''), aliases),
                    studio=COALESCE(NULLIF(?, ''), studio),
                    score=CASE WHEN ? IS NULL THEN score ELSE ? END,
                    air_date=COALESCE(NULLIF(?, ''), air_date),
                    rank=CASE WHEN ? IS NULL THEN rank ELSE ? END,
                    match_state='manual', updated_at=?
                WHERE id=?
                """,
                (bangumi_id, name, name_cn, cover_url, cover_path,
                 total_eps, aliases or "", studio or "",
                 score, score, air_date or "",
                 rank, rank, _now(), subject_id),
            )

    def delete_subject(self, subject_id: int) -> None:
        """删除条目并显式清理关联数据。

        SQLite 默认不开外键级联，需逐表清理；下载记录与订阅绑定只置 NULL。
        """
        with self._cursor() as cur:
            cur.execute("DELETE FROM episodes WHERE subject_id=?", (subject_id,))
            cur.execute("DELETE FROM subject_tags WHERE subject_id=?", (subject_id,))
            cur.execute(
                "UPDATE download_history SET subject_id=NULL WHERE subject_id=?",
                (subject_id,),
            )
            cur.execute(
                "UPDATE rss_sources SET local_subject_id=NULL"
                " WHERE local_subject_id=?",
                (subject_id,),
            )
            cur.execute(
                "UPDATE rss_sources SET save_subject_id=NULL"
                " WHERE save_subject_id=?",
                (subject_id,),
            )
            cur.execute("DELETE FROM subjects WHERE id=?", (subject_id,))

    # ---------- 聚合展示 ----------
    def list_series_groups(self) -> dict[str, list[Subject]]:
        """按 series_name 分组（空 series_name 视为独立条目）。"""
        groups: dict[str, list[Subject]] = {}
        for s in self.list_subjects():
            key = s.series_name or ""
            groups.setdefault(key, []).append(s)
        return groups

    def count_locally_watched_eps(self, subject_id: int) -> int:
        """本地已看集数（订阅页「已完成集数」）。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM episodes WHERE subject_id=? AND watched=1",
                (subject_id,),
            )
            return int(cur.fetchone()["n"])

    def max_watched_ep_index(self, subject_id: int) -> int:
        """本地已看的最大正片集号（「看到第几集」），没看过返回 0。

        只统计正片并向下取整，不能用已看条数代替。
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT MAX(ep_index) AS m FROM episodes"
                " WHERE subject_id=? AND watched=1"
                " AND (ep_label IS NULL OR ep_label='')",
                (subject_id,),
            )
            row = cur.fetchone()
            if not row or row["m"] is None:
                return 0
            try:
                return int(float(row["m"]))
            except (TypeError, ValueError):
                return 0

    def subject_watched_ep_count(self, subject_id: int) -> int:
        """本地与远端去重后的已看正片集数（按集号 UNION，只数正片）。"""
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM (
                    SELECT CAST(ep_index AS REAL) AS idx FROM episodes
                     WHERE subject_id=? AND watched=1
                       AND ep_index IS NOT NULL
                       AND (ep_label IS NULL OR ep_label='')
                    UNION
                    SELECT CAST(ep_index AS REAL) FROM watched_episodes
                     WHERE subject_id=? AND ep_index IS NOT NULL
                       AND ep_index>0
                )
                """,
                (int(subject_id), int(subject_id)),
            )
            return int(cur.fetchone()["n"])

    def max_ep_index_from_watched(self, subject_id: int) -> int:
        """已看过的最大正片集号（本地 + 远端），无任何记录返回 0。

        返回 0 表示确实没有逐集记录，调用方可据此回退 ep_status。
        """
        local = self.max_watched_ep_index(subject_id)
        remote = 0
        try:
            with self._cursor() as cur:
                cur.execute(
                    "SELECT MAX(ep_index) AS m FROM watched_episodes"
                    " WHERE subject_id=? AND ep_index IS NOT NULL"
                    " AND ep_index>0",
                    (subject_id,),
                )
                row = cur.fetchone()
                if row and row["m"] is not None:
                    remote = int(float(row["m"]))
        except (TypeError, ValueError):
            remote = 0
        except Exception as e:          # pragma: no cover - 防御性
            log.warning("读取远端已看最大集号失败 subject_id=%s: %s",
                        subject_id, e)
            return local
        return max(local, remote)

    def subject_all_watched(self, subject_id: int) -> bool:
        """是否已看完全部正片：已看集数 ≥ total_eps。

        按集数而非最大集号比较，兼容跨季连续编号；total_eps 为 0 时不判完结。
        """
        subj = self.get_subject(subject_id)
        if subj is None:
            return False
        total = int(subj.total_eps or 0)
        if total <= 0:
            return False
        return self.subject_watched_ep_count(subject_id) >= total

    def list_local_ep_indices(self, subject_id: int) -> set[float]:
        """本地已有集数序号集合（三层查重第一层）。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT ep_index FROM episodes WHERE subject_id=?", (subject_id,)
            )
            return {float(r["ep_index"]) for r in cur.fetchall() if r["ep_index"] is not None}

    # ---------- 在看缓存 ----------
    def replace_inprogress_cache(self, items: list[dict],
                                 truncated: bool = False) -> None:
        """整体替换收藏缓存并顺带对齐 subjects.collect_type。

        truncated=True 时跳过「名单外即取消收藏」的清理（拉取触顶截断）。
        """
        now = _now()
        with self._cursor() as cur:
            # 先保留 local_at：DELETE + 重插会清掉它，而它只由本地写入维护。
            local_marks = {
                int(r["bangumi_id"]): r["local_at"]
                for r in cur.execute(
                    "SELECT bangumi_id, local_at FROM inprogress_cache"
                    " WHERE local_at IS NOT NULL AND local_at != ''")
            }
            cur.execute("DELETE FROM inprogress_cache")
            cur.executemany(
                """
                INSERT OR REPLACE INTO inprogress_cache
                    (bangumi_id, name, name_cn, cover_url,
                     ep_status, total_eps, collect_type, updated_at,
                     collection_updated_at, local_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        it.get("bangumi_id"),
                        it.get("name", ""),
                        it.get("name_cn", ""),
                        it.get("cover_url", ""),
                        int(it.get("ep_status") or 0),
                        int(it.get("total_eps") or 0),
                        int(it.get("collect_type") or 3),
                        now,
                        it.get("collection_updated_at") or "",
                        local_marks.get(int(it.get("bangumi_id") or 0)) or "",
                    )
                    for it in items
                    if it.get("bangumi_id")
                ],
            )
            # ① 缓存里有的条目写回本地快照（例外判据见 _COLLECT_TYPE_BACKFILL_SQL）。
            cur.execute(_COLLECT_TYPE_BACKFILL_SQL)
            # ② 全量拉取下名单外的已匹配条目视为已取消收藏，本地清为未知；
            #    截断时名单不完整，跳过以保留旧值。
            if not truncated:
                cur.execute(_COLLECT_TYPE_CLEAR_STALE_SQL)
                if cur.rowcount:
                    log.info("同步：%s 个条目已不在收藏里，本地状态清为未知",
                             cur.rowcount)

    def load_inprogress_cache(
        self, collect_type: Optional[int] = None
    ) -> list[InProgressItem]:
        """按 Bangumi 收藏修改时间倒序列出缓存。

        Args:
            collect_type: 只取该状态（2=看过，3=在看）；None 取全部。
        """
        where, params = "", ()
        if collect_type is not None:
            # COALESCE 兜住迁移前写入的行（collect_type 为 NULL 时按"看过"）
            where = "WHERE COALESCE(collect_type, 2) = ?"
            params = (int(collect_type),)
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT * FROM inprogress_cache
                {where}
                ORDER BY COALESCE(NULLIF(collection_updated_at, ''), updated_at)
                         DESC,
                         name_cn
                """,
                params,
            )
            # 只取数据类认识的列，表新增列不会导致构造报 TypeError。
            fields = {f.name for f in dc_fields(InProgressItem)}
            return [
                InProgressItem(**{k: v for k, v in dict(r).items()
                                  if k in fields})
                for r in cur.fetchall()
            ]

    def inprogress_cache_age(self) -> Optional[float]:
        """缓存距今秒数；无缓存返回 None。"""
        with self._cursor() as cur:
            cur.execute("SELECT MAX(updated_at) AS t FROM inprogress_cache")
            row = cur.fetchone()
            if not row or not row["t"]:
                return None
            try:
                dt = datetime.fromisoformat(row["t"])
            except ValueError:
                return None
            return (datetime.now(dt.tzinfo) - dt).total_seconds()

    # ---------- 更新文案缓存 ----------
    #
    # 更新文案缓存与 schema_version 同放 meta 表，只存一条。
    _UPDATE_NOTES_KEY = "update_notes"

    def load_update_notes(self, tag: str) -> str:
        """读取与 tag 匹配的缓存更新内容，不匹配或无缓存时返回空串。

        Args:
            tag: 远端版本号。
        """
        with self._cursor() as cur:
            cur.execute("SELECT value FROM meta WHERE key=?",
                        (self._UPDATE_NOTES_KEY,))
            row = cur.fetchone()
        if not row or not row["value"]:
            return ""
        try:
            data = json.loads(row["value"])
        except (TypeError, ValueError):
            return ""
        if not isinstance(data, dict) or str(data.get("tag") or "") != tag.strip():
            return ""
        return str(data.get("notes") or "")

    def save_update_notes(self, tag: str, notes: str) -> None:
        """按版本号覆盖保存更新内容；空正文或空版本号时删除旧缓存。

        Args:
            tag: 远端版本号。
            notes: 「更新内容」小节的 Markdown 正文。
        """
        key = self._UPDATE_NOTES_KEY
        with self._cursor() as cur:
            if not tag.strip() or not notes:
                cur.execute("DELETE FROM meta WHERE key=?", (key,))
                return
            cur.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (key, json.dumps({"tag": tag.strip(), "notes": notes},
                                 ensure_ascii=False)),
            )

    # ---------- 排名 / 评分刷新 ----------
    #
    # 排名/评分刷新时间存在 meta 表（只有一两个键，不单独建表）。
    _RANK_REFRESH_KEY = "rank_refreshed_at"

    def rank_refresh_age(self) -> Optional[float]:
        """距上次刷新排名多少秒；从未刷新过返回 None。"""
        with self._cursor() as cur:
            cur.execute("SELECT value FROM meta WHERE key=?",
                        (self._RANK_REFRESH_KEY,))
            row = cur.fetchone()
        if not row or not row["value"]:
            return None
        try:
            dt = datetime.fromisoformat(row["value"])
        except ValueError:
            return None
        return (datetime.now(dt.tzinfo) - dt).total_seconds()

    def mark_rank_refreshed(self) -> None:
        """记下"刚刚刷新过排名"（无论成功几条都记 —— 见调用方说明）。"""
        with self._cursor() as cur:
            cur.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (self._RANK_REFRESH_KEY, _now()),
            )

    def subjects_needing_rank(self) -> list[tuple[int, int]]:
        """需要刷新排名/评分的已匹配条目：`[(本地 id, bangumi_id), ...]`。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT id, bangumi_id FROM subjects "
                "WHERE bangumi_id IS NOT NULL AND bangumi_id > 0 "
                "ORDER BY id"
            )
            return [(int(r["id"]), int(r["bangumi_id"]))
                    for r in cur.fetchall()]

    def update_rank_score(self, subject_id: int, rank: Optional[int],
                          score: Optional[float]) -> None:
        """只更新 rank / score 两列（不动 updated_at）。"""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE subjects SET rank=?, score=? WHERE id=?",
                (rank, score, int(subject_id)),
            )

    # ---------- 集级观看记录 ----------
    @staticmethod
    def _watched_ep_rows(items: list[dict]) -> list[tuple]:
        """集级记录 dict → executemany 用的元组序列。"""
        return [
            (
                int(it.get("bangumi_ep_id") or 0),
                int(it.get("subject_id") or 0),
                int(it.get("bangumi_id") or 0),
                it.get("subject_name") or "",
                float(it.get("ep_index") or 0),
                it.get("ep_name") or "",
                it.get("watched_at") or "",
            )
            for it in items
            if it.get("bangumi_ep_id")
        ]

    def replace_subject_watched_episodes(
        self,
        bangumi_id: int,
        items: list[dict],
        collection_updated_at: str,
        ep_status: int,
    ) -> None:
        """按单部替换集级记录并写入同步水位（同一事务）。

        入参为空也要执行（成功但无记录也是终态），水位与记录必须同事务。
        """
        rows = self._watched_ep_rows(items)
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM watched_episodes WHERE bangumi_id=?",
                (int(bangumi_id),),
            )
            if rows:
                cur.executemany(
                    """
                    INSERT OR REPLACE INTO watched_episodes
                        (bangumi_ep_id, subject_id, bangumi_id, subject_name,
                         ep_index, ep_name, watched_at)
                    VALUES (?,?,?,?,?,?,?)
                    """,
                    rows,
                )
            cur.execute(
                """
                INSERT OR REPLACE INTO ep_sync_state
                    (bangumi_id, collection_updated_at, ep_status, ep_rows,
                     synced_at)
                VALUES (?,?,?,?,?)
                """,
                (
                    int(bangumi_id),
                    collection_updated_at or "",
                    int(ep_status or 0),
                    len(rows),
                    _now(),
                ),
            )

    def list_watched_episodes(self, limit: int = 5000) -> list[dict]:
        """按标记时间倒序列出集级观看记录。

        Args:
            limit: 最大返回行数，默认 5000 以容纳全量历史。
        """
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT bangumi_ep_id, subject_id, bangumi_id, subject_name,
                       ep_index, ep_name, watched_at
                FROM watched_episodes
                WHERE watched_at IS NOT NULL AND watched_at != ''
                ORDER BY watched_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]

    def pending_uploads(
        self, subject_ids: Optional[list[int]] = None
    ) -> dict[int, list[dict]]:
        """本地看过且本地未确认同步的集（候选判据，上传前还会 GET 核对）。

        Args:
            subject_ids: 限定条目，None 取全部。
        Returns:
            `{subject_id: [{episode_id, bangumi_ep_id, ep_index, ep_title}]}`。
        """
        where, params = "", []
        if subject_ids:
            ids = [int(i) for i in subject_ids if i]
            if not ids:
                return {}
            where = " AND e.subject_id IN (%s)" % ",".join("?" for _ in ids)
            params = ids
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT e.subject_id AS sid, e.bangumi_ep_id AS ep_id,
                       e.id AS episode_id, e.ep_index AS ep_index,
                       e.title AS ep_title
                FROM episodes e
                LEFT JOIN watched_episodes w ON w.bangumi_ep_id = e.bangumi_ep_id
                WHERE e.watched = 1 AND e.bangumi_ep_id > 0
                  AND w.bangumi_ep_id IS NULL{where}
                ORDER BY e.subject_id, e.ep_index
                """,
                params,
            )
            out: dict[int, list[dict]] = {}
            for r in cur.fetchall():
                out.setdefault(int(r["sid"]), []).append(
                    {"bangumi_ep_id": int(r["ep_id"]),
                     # 本地集 id：小窗勾选的单位就是它（一行 = 一集）
                     "episode_id": int(r["episode_id"]),
                     "ep_index": float(r["ep_index"] or 0),
                     "ep_title": r["ep_title"] or ""})
            return out

    def blocked_upload_counts(
        self, subject_ids: Optional[list[int]] = None
    ) -> dict[int, int]:
        """`{subject_id: 本地看过但没有集号、无法补传的集数}`。"""
        where, params = "", []
        if subject_ids:
            ids = [int(i) for i in subject_ids if i]
            if not ids:
                return {}
            where = " AND subject_id IN (%s)" % ",".join("?" for _ in ids)
            params = ids
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT subject_id AS sid, COUNT(*) AS n
                FROM episodes
                WHERE watched = 1 AND (bangumi_ep_id IS NULL OR bangumi_ep_id = 0){where}
                GROUP BY subject_id
                """,
                params,
            )
            return {int(r["sid"]): int(r["n"]) for r in cur.fetchall()}

    def upsert_watched_episodes(self, items: list[dict]) -> int:
        """按 bangumi_ep_id upsert 集级记录（上传成功后立刻写回本地）。"""
        rows = self._watched_ep_rows(items)
        if not rows:
            return 0
        with self._cursor() as cur:
            cur.executemany(
                """
                INSERT OR REPLACE INTO watched_episodes
                    (bangumi_ep_id, subject_id, bangumi_id, subject_name,
                     ep_index, ep_name, watched_at)
                VALUES (?,?,?,?,?,?,?)
                """,
                rows,
            )
            return len(rows)

    def watched_episode_ids(self, bangumi_id: int) -> set[int]:
        """本地记录里已标记看过的集 ID 集合（不等于远端真相，重发前须核对）。"""
        with self._cursor() as cur:
            cur.execute(
                "SELECT bangumi_ep_id FROM watched_episodes WHERE bangumi_id=?",
                (int(bangumi_id),),
            )
            return {int(r["bangumi_ep_id"]) for r in cur.fetchall()}

    def clear_watched_episodes(self) -> None:
        """清空集级观看记录。"""
        with self._cursor() as cur:
            cur.execute("DELETE FROM watched_episodes")

    def count_watched_episodes(self) -> int:
        """返回集级观看记录条数。"""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM watched_episodes")
            return int(cur.fetchone()["n"])

    # ---------- 同步水位 ----------
    def load_ep_sync_state(self) -> dict[int, EpSyncState]:
        """一次读出全部水位，供 `sync_candidates()` 判断哪些部要重拉。"""
        with self._cursor() as cur:
            cur.execute("SELECT * FROM ep_sync_state")
            return {
                int(r["bangumi_id"]): EpSyncState(**dict(r))
                for r in cur.fetchall()
            }

    def clear_ep_sync_state(self) -> None:
        """清空水位（强制全量重新同步）；不影响 watched_episodes。"""
        with self._cursor() as cur:
            cur.execute("DELETE FROM ep_sync_state")

    def clear_ep_sync_state_for(self, bangumi_id: int) -> None:
        """让单个条目下次刷新时重拉（本软件自己标记完一集后调用）。"""
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM ep_sync_state WHERE bangumi_id=?",
                (int(bangumi_id),),
            )

    def count_ep_sync_state(self) -> int:
        """返回水位行数。"""
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM ep_sync_state")
            return int(cur.fetchone()["n"])

    # ---------- 订阅源 ----------
    def add_rss_source(
        self,
        name: str,
        url: str,
        local_subject_id: Optional[int] = None,
        bangumi_id: Optional[int] = None,
        rule: str = "new_only",
    ) -> int:
        """新增或更新订阅源（按 url 去重），返回 id。"""
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO rss_sources
                    (name, url, local_subject_id, bangumi_id, enabled, rule,
                     created_at)
                VALUES (?,?,?,?,1,?,?)
                ON CONFLICT(url) DO UPDATE SET name=excluded.name
                """,
                (name, url, local_subject_id, bangumi_id, rule, _now()),
            )
            cur.execute("SELECT id FROM rss_sources WHERE url=?", (url,))
            return int(cur.fetchone()["id"])

    def list_rss_sources(self, only_enabled: bool = False) -> list[RssSource]:
        """列出订阅源，可按启用状态过滤。"""
        sql = "SELECT * FROM rss_sources"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY id"
        with self._cursor() as cur:
            cur.execute(sql)
            out: list[RssSource] = []
            for r in cur.fetchall():
                d = dict(r)
                d["enabled"] = bool(d["enabled"])
                # SQLite 存 0/1，统一转 bool 与 enabled 保持一致。
                if "downloader_saved" in d:
                    d["downloader_saved"] = bool(d["downloader_saved"])
                out.append(RssSource(**d))
            return out

    def update_rss_source(self, source_id: int, **fields: Any) -> None:
        """按白名单字段更新订阅源。"""
        allowed = {
            "name", "url", "local_subject_id", "bangumi_id", "enabled",
            "rule", "last_poll_at", "last_error",
            # v12
            "must_include", "must_exclude", "save_subject_id",
            # v13
            "downloader_saved",
        }
        cols = {k: v for k, v in fields.items() if k in allowed}
        if not cols:
            return
        assignments = ",".join(f"{k}=?" for k in cols)
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE rss_sources SET {assignments} WHERE id=?",
                [*cols.values(), source_id],
            )

    def delete_rss_source(self, source_id: int) -> None:
        """删除订阅源。"""
        with self._cursor() as cur:
            cur.execute("DELETE FROM rss_sources WHERE id=?", (source_id,))

    # ---------- 下载记录 ----------
    # 视为「已下载过、不必重试」的状态；failed 不算，修好后应可重试。
    _DOWNLOADED_STATES = ("pending", "pushed", "downloading", "done", "skipped")

    def is_episode_downloaded(self, source_id: int, ep_index: float) -> bool:
        """第三层查重：该订阅的该集是否已有有效的下载记录（failed 不算）。"""
        marks = ",".join("?" for _ in self._DOWNLOADED_STATES)
        with self._cursor() as cur:
            cur.execute(
                f"SELECT 1 FROM download_history"
                f" WHERE source_id=? AND ep_index=? AND status IN ({marks})"
                f" LIMIT 1",
                (source_id, float(ep_index), *self._DOWNLOADED_STATES),
            )
            return cur.fetchone() is not None

    def add_download_record(
        self,
        source_id: int,
        ep_index: float,
        torrent_title: str,
        magnet: str,
        subject_id: Optional[int] = None,
        status: str = "pending",
    ) -> int:
        """写入/更新下载记录并返回 id；重置 last_error 与 scanned_at。"""
        now = _now()
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO download_history
                    (source_id, subject_id, ep_index, torrent_title,
                     magnet, status, last_error, created_at, updated_at)
                VALUES (?,?,?,?,?,?,'',?,?)
                ON CONFLICT(source_id, ep_index) DO UPDATE SET
                    torrent_title=excluded.torrent_title,
                    magnet=excluded.magnet,
                    status=excluded.status,
                    -- 刷新指向且不擦掉已有绑定（未匹配轮次会给出空值）
                    subject_id=COALESCE(excluded.subject_id, download_history.subject_id),
                    last_error='',
                    -- 重新下发属于新一轮，清除上一轮的已扫标记
                    scanned_at=NULL,
                    updated_at=excluded.updated_at
                """,
                (source_id, subject_id, float(ep_index), torrent_title,
                 magnet, status, now, now),
            )
            cur.execute(
                "SELECT id FROM download_history WHERE source_id=? AND ep_index=?",
                (source_id, float(ep_index)),
            )
            return int(cur.fetchone()["id"])

    def update_download_status(
        self,
        record_id: int,
        status: str,
        torrent_hash: str = "",
        last_error: Optional[str] = None,
    ) -> None:
        """更新记录状态；last_error 非 None 时才写入失败原因。"""
        with self._cursor() as cur:
            sets = ["status=?", "updated_at=?"]
            args: list = [status, _now()]
            if torrent_hash:
                sets.append("torrent_hash=?")
                args.append(torrent_hash)
            if last_error is not None:
                sets.append("last_error=?")
                args.append(str(last_error))
            args.append(record_id)
            cur.execute(
                f"UPDATE download_history SET {','.join(sets)} WHERE id=?",
                args,
            )

    def mark_download_scanned(self, record_id: int) -> None:
        """标记该下载记录已因下载完成触发过自动扫描；须在扫描真正发起后调用。"""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE download_history SET scanned_at=?, updated_at=? WHERE id=?",
                (_now(), _now(), int(record_id)),
            )

    def set_download_records_subject(self, record_ids: list[int],
                                     subject_id: Optional[int]) -> int:
        """把若干下载记录的 subject_id 修正为当前解析出的本地条目。

        不碰 status 与 scanned_at（调用时记录可能仍在下载中）。
        """
        ids = [int(i) for i in record_ids if i]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE download_history SET subject_id=?, updated_at=?"
                f" WHERE id IN ({marks})",
                [int(subject_id) if subject_id else None, _now(), *ids],
            )
            return int(cur.rowcount or 0)

    def list_downloads(self, source_id: Optional[int] = None) -> list[DownloadRecord]:
        """下载记录，按创建时间倒序（同秒按集号倒序）。

        重新下发不改 created_at，顺序不会因状态更新而跳动。
        """
        with self._cursor() as cur:
            if source_id is None:
                cur.execute(
                    "SELECT * FROM download_history "
                    "ORDER BY created_at DESC, ep_index DESC")
            else:
                cur.execute(
                    "SELECT * FROM download_history WHERE source_id=? "
                    "ORDER BY created_at DESC, ep_index DESC",
                    (source_id,),
                )
            return [DownloadRecord(**dict(r)) for r in cur.fetchall()]

    def count_downloads_by_status(self, source_id: int) -> dict[str, int]:
        """按状态统计该订阅的下载记录数。"""
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT status, COUNT(*) AS n FROM download_history
                WHERE source_id=? GROUP BY status
                """,
                (source_id,),
            )
            return {r["status"]: int(r["n"]) for r in cur.fetchall()}
