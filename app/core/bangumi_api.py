"""Bangumi API 客户端。

- 所有 HTTP 调用统一封装在此
- 支持代理、重试、异常转换为 BangumiError
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, Optional

from app import USER_AGENT
from app.utils import bgm_log

log = logging.getLogger(__name__)

# 从 URL 里反解条目 ID（记日志时把 ID 换成动漫名）
_SUBJECT_ID_RE = re.compile(r"/v0/subjects/(\d+)")

# 条目类型（subject_type）
SUBJECT_TYPE_BOOK = 1
SUBJECT_TYPE_ANIME = 2
SUBJECT_TYPE_MUSIC = 3
SUBJECT_TYPE_GAME = 4
SUBJECT_TYPE_REAL = 6

# 收藏类型（type）
COLLECT_TYPE_WISH = 1      # 想看
COLLECT_TYPE_DONE = 2      # 看过
COLLECT_TYPE_DOING = 3     # 在看
COLLECT_TYPE_ON_HOLD = 4   # 搁置
COLLECT_TYPE_DROPPED = 5   # 抛弃

# 收藏类型的中文名。**唯一权威定义**：界面与日志都从这里取，避免字面量漂移；
# 顺序即界面顺序（与 Bangumi 官网一致）。
COLLECT_TYPE_NAMES: dict[int, str] = {
    COLLECT_TYPE_WISH: "想看",
    COLLECT_TYPE_DONE: "看过",
    COLLECT_TYPE_DOING: "在看",
    COLLECT_TYPE_ON_HOLD: "搁置",
    COLLECT_TYPE_DROPPED: "抛弃",
}


class BangumiError(RuntimeError):
    """Bangumi API 业务异常。"""


# 401/403 时给用户看的那句话。必须点明"过期"并说清动作（去设置页换 Token）——
# requests 的原文（`401 Client Error: ...`）看不出该做什么。
TOKEN_EXPIRED_HINT = "Token 已过期或无效（请到设置页重新填写 Access Token）"

# 读接口（拉收藏 / 逐集记录）专用的那句：除了换 Token，还得勾权限。
# 读要 `read:collection`，写（标记看过 / 改收藏状态）要 `write:collection`，
# 少勾任何一项都会失败，所以两个都点明。
TOKEN_EXPIRED_READ_HINT = (
    "Token 已过期或无效（请到设置页重新生成，并勾选「获取用户收藏」"
    "和「修改用户收藏」两项权限）")


class BangumiAuthError(BangumiError):
    """Token 已过期 / 无效 / 权限不足（401/403）。"""


class BangumiDisabledError(BangumiError):
    """Bangumi 总开关已关闭（所有请求在发出前被拒绝）。"""


class BangumiNotFound(BangumiError):
    """HTTP 404 —— 资源不存在。

    404 有两种含义：「本来就没有」（未收藏）是正常结论，「请求发错了」才是故障。
    单独一个类让调用方能把"确实没有"与"没查成"分开，否则网络故障会被
    写成本地快照（见 bridges/library 的收藏状态回查）。继承 `BangumiError`。
    """


def describe_connection_error(exc: Exception) -> str:
    """把连接类异常翻译成一句能照着做的提示；认不出来时返回空串。

    按症状分类、**只给症状不给动作** —— 该不该开代理取决于流量走没走代理
    （见 `_network_hint`）。原始异常仍由 `_get` / `_post` 记进日志。
    """
    text = str(exc)
    low = text.lower()
    # 5xx 被重试耗尽：请求**已经到达服务器**，是它对端出错。
    # 别把用户引去查代理。
    m = re.search(r"too many (\d{3}) error responses", text)
    if m:
        return f"Bangumi 服务端故障（连续返回 {m.group(1)}）—— 与本地网络无关，稍后重试"
    if re.search(r"\b5\d\d\b server error", low):
        return "Bangumi 服务端故障（5xx）—— 与本地网络无关，稍后重试"
    if "too many 502" in text or "502" in text:
        return "拿到 502 响应（网关错误）"
    if "reset" in low or "aborted" in low or "eof occurred" in low:
        return "连接被重置（疑似被网络阻断）"
    # **读超时 ≠ 连接超时**：`Read timed out` 说明 TCP 已建立、请求已发出，
    # 只是对端不回数据 —— 链路是通的，多半是服务端慢或代理接了 CONNECT
    # 却没往下转发。
    m = re.search(r"read timeout=([\d.]+)", text, re.I)
    if m or "read timed out" in low or "readtimeout" in low:
        waited = f" {float(m.group(1)):g} 秒内" if m else "超时时间内"
        return (f"服务器无响应（连接已建立，但{waited}没有返回数据）"
                "—— 可能是 Bangumi 服务繁忙/故障，也可能是代理节点卡住")
    # 连接超时：TCP 都没建起来，才属于"被阻断 / 节点不通"。
    if "connect timeout" in low or ("connection to" in low
                                    and "timed out" in low):
        return "连接超时（无法建立连接）—— 疑似被网络阻断或代理节点不通"
    if "timed out" in low or "timeout" in low:
        return "连接超时（疑似被阻断或节点不通）"
    if "ssl" in low or "certificate" in low:
        return "TLS 握手失败（疑似被中间设备干扰）"
    if "max retries" in low:
        return "多次重试仍失败（网络不通）"
    return ""


def is_server_side_error(exc: Exception) -> bool:
    """这个失败是不是**服务端**的问题（请求已到达服务器，只是返回了 5xx）。

    服务端故障时流量已经通了，提示里就不该再让用户去查代理。
    """
    text = str(exc)
    if re.search(r"too many \d{3} error responses", text):
        return True
    return bool(re.search(r"\b5\d\d\b", text)) and "server error" in text.lower()


# infobox 里"别名"行的 key。Bangumi 的简体/繁体 wiki 用词不同，都收进来；
# 小写 "alias" 是少数条目（尤其英文译名条目）的写法。
_ALIAS_KEYS = frozenset({"别名", "別名", "alias"})

# 过滤过短的别名：2 字符以下（如 "AB"、"花"）极易误命中其他作品。
# 按"字符数"而非"词数"算 —— 中文别名一个字就是一个字符。
MIN_ALIAS_LEN = 3


def extract_aliases(subject: dict) -> list[str]:
    """从 subject 响应的 `infobox` 里取出所有别名（去重、保持原顺序）。

    匹配对"名称不相关"一票否决，而本地文件夹常用俗称（「未闻花名」）、
    Bangumi 只有全名 —— 别名能把这类候选救回来。别名本来就在搜索结果里，
    零额外请求。

    注意 `value` 类型不固定：别名行是 `[{"v": str}, ...]`，而「中文名」
    「话数」等是纯字符串，取值必须双分支。
    """
    rows = subject.get("infobox")
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("key", "")).strip().lower() not in _ALIAS_KEYS:
            continue
        value = row.get("value")
        # 形态一：别名行 —— [{"v": "..."}, ...]
        if isinstance(value, list):
            items = [
                str(v.get("v", "")).strip()
                for v in value if isinstance(v, dict)
            ]
        # 形态二：纯字符串（少数条目如此）
        elif isinstance(value, str):
            items = [value.strip()]
        else:
            items = []
        for name in items:
            if len(name) < MIN_ALIAS_LEN or name in seen:
                continue
            seen.add(name)
            out.append(name)
    return out


def extract_score(subject: dict) -> Optional[float]:
    """从 `rating.score` 取评分（0~10）；取不到返回 None。

    **0 表示"暂无评分"而不是"0 分"**，所以 0 也按缺值返回 None（排序排最后），
    否则这些条目会像真打了 0 分一样垫底。
    """
    rating = subject.get("rating")
    if not isinstance(rating, dict):
        return None
    raw = rating.get("score")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def extract_rank(subject: dict) -> Optional[int]:
    """从 `rating.rank` 取排名；取不到（含 0 = 未排名）返回 None。

    评分只有一位小数、同分极多，按它排等于按原顺序排；`rank` 是站内唯一
    名次，排出来才和网页排行榜一致。
    """
    rating = subject.get("rating")
    if not isinstance(rating, dict):
        return None
    raw = rating.get("rank")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def extract_air_date(subject: dict) -> str:
    """取首播日期并规范成 `YYYY-MM-DD`；取不到返回空串。

    Bangumi 偶尔只给 `"2026-01"` / `"2026"`，一律补零到定长 —— 这样字符串
    字典序就等于时间序，排序不必解析成日期对象。
    """
    raw = subject.get("date")
    if not isinstance(raw, str):
        return ""
    parts = [p for p in raw.strip().split("-") if p]
    if not parts:
        return ""
    # 只取数字段，防止 "2026-01-09 " 之类的脏数据
    nums: list[str] = []
    for p in parts[:3]:
        digits = "".join(ch for ch in p if ch.isdigit())
        if not digits:
            break
        nums.append(digits)
    if not nums:
        return ""
    year = nums[0]
    month = nums[1] if len(nums) > 1 else "01"
    day = nums[2] if len(nums) > 2 else "01"
    return f"{year}-{int(month):02d}-{int(day):02d}"


# infobox 里"动画制作"那一行的 key（简繁/日文写法都收）。
# **故意不收「製作」/「制作」**：那一行是制作委员会（一长串出资方），
# 拿来当公司名只会得到无意义文本。
_STUDIO_KEYS = frozenset({
    "动画制作", "动画制作公司", "动画制作会社",
    "アニメーション制作", "アニメ制作", "アニメーション制作会社",
})

#: 动画制作公司词表：**官方名 → 其他写法**（日文名 / 英文名 / 中文俗称）。
#:
#: 两个用途：① 各种写法都归到同一个官方名，否则同一家会在筛选面板里裂成
#: 好几个选项；② 认出"哪些 tag 是公司名"（见 is_studio_name），好从标签栏摘掉
#: —— 公司已在"制作公司"栏单列。
#:
#: 必须是词表而不是启发式：MAPPA、ufotable、SHAFT、京阿尼 都长得不像公司名。
#: 表外的新公司会照常落在"其他"栏，想收编就在这里加一行。
STUDIO_ALIASES: dict[str, tuple[str, ...]] = {
    "京都アニメーション": ("京都动画", "京都アニメ", "Kyoto Animation", "KyotoAnimation"),
    "動画工房": ("动画工房", "Doga Kobo", "DogaKobo"),
    "A-1 Pictures": ("A-1Pictures", "A1 Pictures", "A1Pictures"),
    "MAPPA": ("マッパ",),
    "ufotable": ("ユーフォーテーブル",),
    "WHITE FOX": ("WHITEFOX", "White Fox"),
    "Studio Bind": ("StudioBind", "スタジオバインド"),
    "MADHOUSE": ("MADHouse", "MAD HOUSE", "マッドハウス"),
    "J.C.STAFF": ("JCSTAFF", "JC Staff", "ジェー・シー・スタッフ"),
    "CloverWorks": ("クローバーワークス",),
    "WIT STUDIO": ("WITSTUDIO", "ウィットスタジオ"),
    "P.A.WORKS": ("PAWORKS", "PA Works", "ピーエーワークス"),
    "SHAFT": ("シャフト",),
    "SILVER LINK.": ("SILVERLINK.", "SILVER LINK", "シルバーリンク"),
    "8bit": ("エイトビット", "Eight Bit"),
    "Studio DEEN": ("studiodeen", "スタジオディーン"),
    "Studio五組": ("Studio五组", "スタジオ五組"),
    "Studio Gaina": ("StudioGaina", "ガイナ", "GAINA"),
    "Studio EEK": ("StudioEEK",),
    "C2C": (),
    "Nexus": ("ネクサス",),
    "Feel.": ("フィール",),
    "ZERO-G": ("ゼロジー",),
    "Passione": ("パッショーネ",),
    "Lerche": ("ラルケ",),
    "Bibury Animation Studios": ("BiburyAnimationStudios", "Bibury Animation",
                                 "ビブリーアニメーションスタジオ", "バイブリーアニメーションスタジオ"),
    "キネマシトラス": ("KINEMACITRUS", "KINEMA CITRUS"),
    "CygamesPictures": ("Cygames Pictures", "サイゲームスピクチャーズ"),
    "Production I.G": ("Production.I.G", "ProductionIG", "プロダクションI.G"),
    "SUNRISE": ("サンライズ",),
    "domerica": ("ドメリカ",),
    "TNK": ("ティー・エヌ・ケー",),
    "ドライブ": ("Drive",),
    "ハヤブサフィルム": ("Hayabusa Film",),
    "BONES": ("ボンズ",),
    "TRIGGER": ("トリガー",),
    "東映アニメーション": ("Toei Animation", "ToeiAnimation"),
    "スタジオジブリ": ("Studio Ghibli", "StudioGhibli", "ジブリ"),
    "CoMix Wave Films": ("CoMixWave", "CoMix Wave", "コミックス・ウェーブ"),
    "OLM": ("オー・エル・エム",),
    "ぴえろ": ("スタジオぴえろ", "Pierrot", "Studio Pierrot"),
    "シンエイ動画": ("Shin-Ei Animation", "ShinEi"),
    "トムス・エンタテインメント": ("TMS Entertainment", "TMS", "トムス"),
    "GAINAX": ("ガイナックス",),
    "手塚プロダクション": ("Tezuka Productions", "TezukaProduction"),
    "タツノコプロ": ("Tatsunoko", "竜の子プロダクション"),
    "サテライト": ("Satelight",),
    "ブレインズ・ベース": ("Brain'sBase", "Brains Base", "Brain's Base"),
    "ライデンフィルム": ("LIDEN FILMS", "LIDENFILMS"),
    "GONZO": ("ゴンゾ",),
    "亜細亜堂": ("亚细亚堂",),
    "スタジオコロリド": ("StudioColorido", "Studio Colorido"),
    "サイエンスSARU": ("ScienceSARU", "Science SARU"),
    "ラパントラック": ("LapinTrack", "Lapin Track"),
    "XEBEC": ("ジーベック",),
    "ディオメディア": ("Diomedea", "Diomedéa"),
    "ENGI": ("エンジ",),
    "スタジオKAI": ("StudioKAI", "Studio KAI"),
    "横浜アニメーションラボ": ("Yokohama Animation Lab",),
    "クラウドハーツ": ("Cloud Hearts",),
    "颱風グラフィックス": ("Typhoon Graphics",),
    "絵夢": ("絵梦", "绘梦", "Haoliners"),
    "サンジゲン": ("Sanzigen",),
    "ポリゴン・ピクチュアズ": ("Polygon Pictures", "PolygonPictures"),
    "オレンジ": ("Orange",),
    "ゼクシズ": ("ZEXCS",),
    "マングローブ": ("Manglobe",),
    "セブン・アークス": ("Seven Arcs", "SevenArcs"),
}


#: 有通行中文名的公司：`官方名 → 中文名`，展示时拼成「官方名（中文名）」。
#: Bangumi 多写日文原名，对中文用户不如"京阿尼"直观；没通行中文名的不列。
STUDIO_CN_NAMES: dict[str, str] = {
    "京都アニメーション": "京阿尼",
    "動画工房": "动画工房",
    "WHITE FOX": "白狐",
    "MADHOUSE": "疯屋",
    "ufotable": "飞碟社",
    "BONES": "骨头社",
    "TRIGGER": "扳机社",
    "東映アニメーション": "东映动画",
    "スタジオジブリ": "吉卜力",
    "ぴえろ": "小丑社",
    "シンエイ動画": "新锐动画",
    "手塚プロダクション": "手冢制作",
    "タツノコプロ": "龙之子",
    "亜細亜堂": "亚细亚堂",
    "横浜アニメーションラボ": "横滨动画",
    "颱風グラフィックス": "台风图形",
    "絵夢": "绘梦",
    "キネマシトラス": "橘子社",
    "SUNRISE": "日昇",
    "トムス・エンタテインメント": "TMS",
}


def _norm_studio(name: str) -> str:
    """公司名的比较用归一形：小写 + 去掉空格与标点（`A-1 Pictures` = `a1pictures`）。"""
    return re.sub(r"[\W_]+", "", (name or "").lower())


#: 归一后的写法 → 官方名（模块加载时算一次）
_STUDIO_LOOKUP: dict[str, str] = {
    _norm_studio(name): official
    for official, aliases in STUDIO_ALIASES.items()
    for name in (official, *aliases, STUDIO_CN_NAMES.get(official, ""))
    if _norm_studio(name)
}

#: 合作署名里常见的分隔符：「WIT STUDIO×CloverWorks」「A、B」。
#: **全角也要收**（`＆` U+FF06、`／` U+FF2F）
_STUDIO_SPLIT = re.compile(r"[×✕✗&＆+＋/／、,，;；]|\s+x\s+")


def is_studio_name(name: str) -> bool:
    """这个词是不是**已知的**动画公司名（海报墙据此把公司 tag 从标签栏摘掉）。"""
    return _norm_studio(name) in _STUDIO_LOOKUP


def _latin_alias(official: str) -> str:
    """纯日文官方名挑一个拉丁写法当括号说明：`ドライブ` → `ドライブ（Drive）`。"""
    if re.search(r"[A-Za-z]", official):
        return ""
    for alias in STUDIO_ALIASES.get(official, ()):
        if re.search(r"[A-Za-z]", alias):
            return alias
    return ""


def studio_label(name: str) -> str:
    """公司名 → 展示标签：`官方名（中文名）`，没有中文名就是官方名。

    **标签是存进数据库的**（subjects.studio），不是渲染时才拼。
    """
    text = (name or "").strip()
    if not text:
        return ""
    official = _STUDIO_LOOKUP.get(_norm_studio(text), text)
    cn = STUDIO_CN_NAMES.get(official, "") or _latin_alias(official)
    if cn and _norm_studio(cn) != _norm_studio(official):
        return "%s（%s）" % (official, cn)
    return official


def extract_studio(subject: dict) -> str:
    """从 infobox 里取**动画制作**（= 制作公司）；取不到返回空串。

    只认 `动画制作` 这一行（见 _STUDIO_KEYS），`製作` 是制作委员会。
    名字经词表归一后按 `studio_label` 拼中文名；合作署名（`A×B`）拆开用
    ` / ` 连接，海报墙按 ` / ` 分别匹配。
    """
    for row in subject.get("infobox") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("key", "")).strip() not in _STUDIO_KEYS:
            continue
        value = row.get("value")
        # 与别名行同样：value 可能是 [{"v": str}, ...] 也可能是纯字符串
        if isinstance(value, list):
            items = [str(v.get("v", "")).strip()
                     for v in value if isinstance(v, dict)]
        elif isinstance(value, str):
            items = [value.strip()]
        else:
            items = []
        labels: list[str] = []
        for part in items:
            for name in _STUDIO_SPLIT.split(part):
                label = studio_label(name)
                if label and label not in labels:
                    labels.append(label)
        if labels:
            return " / ".join(labels)
    return ""


#: `/v0/subjects/{id}/persons` 里"动画制作"这个关系名的各种写法
_STUDIO_RELATIONS = frozenset({
    "动画制作", "アニメーション制作", "アニメ制作", "动画制作公司",
})


class BangumiClient:
    """对 https://api.bgm.tv 的轻量封装。"""

    def __init__(
        self,
        token: str = "",
        api_base: str = "https://api.bgm.tv",
        proxy: str = "",
        user_agent: str = USER_AGENT,   # 合规 UA 见 app/__init__.py 的说明
        # 单次请求的超时（连接 + 读取）。
        timeout: float = 6.0,
        fast_probe: bool = False,
        # **fast_batch：后台批量任务（集标题补全）专用的快速失败模式。**
        # 默认策略最坏能拖十几秒，会拖垮退出（`QmlApp.shutdown()` 只等 7 秒，
        # 等不到就留下运行中的 QThread → qFatal）。补全本来就靠调度器退避重试，
        # 所以这里只重试 1 次、只对 GET：配合 timeout=3，最坏 ≈ 6.5s。
        fast_batch: bool = False,
        # 配置里的「用户 ID」= `/v0/me` 的 `username`（**不是昵称**）。
        # 只有少数端点要它（`-` 占位符在那里不生效，见 get_collection）；
        # 留空时由 `resolve_username()` 现解析并缓存。
        username: str = "",
        enabled: bool = True,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        # 总开关：关闭时所有请求在发出前被拒绝（最后一道防线；调用方
        # 也会提前短路，避免启动线程 / 显示"正在拉取…"）。
        self.enabled = bool(enabled)
        # 是否配了 Token —— 凭据是否齐全，只决定需要登录的操作能否成功。
        # **不能用 `_api is None` 判断**：qml_app 无论有没有 Token 都会构造
        # 客户端（只是不带 Authorization 头），没这个标志就会 POST → 401 → 回滚，
        # 表现为"点了没反应"（见 bridges/library.setCollectType）。
        self.has_token = bool(token)
        self._configured_username = (username or "").strip()
        self._resolved_username = ""
        self._token = token
        self._proxy = proxy
        self._user_agent = user_agent
        self._fast_probe = fast_probe
        self._fast_batch = fast_batch
        self._session_lock = threading.Lock()
        self._session = None
        self._write_session_obj = None

    @property
    def session(self):
        """读会话（首次访问时延迟创建）。"""
        self._ensure_sessions()
        return self._session

    @property
    def _write_session(self):
        """写会话（首次访问时延迟创建）。"""
        self._ensure_sessions()
        return self._write_session_obj

    def _ensure_sessions(self) -> None:
        """首次访问会话时再导入 requests 并创建读写会话。"""
        if self._session is not None:
            return
        with self._session_lock:
            if self._session is not None:
                return
            self._create_sessions()

    def _create_sessions(self) -> None:
        """创建读写会话；调用方需持有 _session_lock。"""
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        # fast_probe（设置页检测）不重试；fast_batch（标题补全）只对 GET 重试 1 次。
        if self._fast_probe:
            retry = Retry(
                total=0,
                backoff_factor=0,
                status_forcelist=(),
                allowed_methods=frozenset(["GET"]),
            )
        elif self._fast_batch:
            retry = Retry(
                total=1, connect=1, read=1,
                backoff_factor=0.5,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset(["GET"]),
            )
        else:
            # 读会话允许 GET 与只读 POST；写会话不重试读超时，避免重复产生动态。
            retry = Retry(
                total=3, connect=1, read=3,
                backoff_factor=0.5,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset(["GET", "POST"]),
            )
        adapter = HTTPAdapter(max_retries=retry)
        read_session = requests.Session()
        read_session.mount("https://", adapter)
        read_session.mount("http://", adapter)
        read_session.headers.update({
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        })
        if self._token:
            read_session.headers["Authorization"] = f"Bearer {self._token}"
        if self._proxy:
            read_session.proxies = {"http": self._proxy, "https": self._proxy}
            # 必须同时关 trust_env，否则系统代理会顶掉设置页填写的代理。
            read_session.trust_env = False

        write_retry = Retry(
            total=1, connect=1, read=0,
            backoff_factor=0.5,
            status_forcelist=(),
            allowed_methods=frozenset(),
        )
        write_session = requests.Session()
        wadapter = HTTPAdapter(max_retries=write_retry)
        write_session.mount("https://", wadapter)
        write_session.mount("http://", wadapter)
        write_session.headers.update(dict(read_session.headers))
        write_session.proxies = dict(read_session.proxies)
        write_session.trust_env = read_session.trust_env

        self._session = read_session
        self._write_session_obj = write_session

    # ---------- 底层 ----------
    @staticmethod
    def _subject_label(path: str, params: dict) -> str:
        """反解条目 ID，返回可直接拼进日志的「（动漫名 bgm=id）」。

        ID 可能来自路径（`/v0/subjects/{id}`）或查询参数 `subject_id`。
        """
        m = _SUBJECT_ID_RE.search(path)
        if m:
            return bgm_log.describe(int(m.group(1)))
        sid = params.get("subject_id")
        if sid:
            return bgm_log.describe(int(sid))
        return ""

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise BangumiDisabledError("Bangumi 已关闭（请在设置页启用）")

    def _get(self, path: str, **params: Any) -> Any:
        import requests
        self._require_enabled()
        url = f"{self.api_base}{path}"
        label = self._subject_label(path, params)
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()
        except requests.HTTPError as e:
            status = getattr(e.response, "status_code", 0)
            if status in (401, 403):
                log.warning("Bangumi GET %s 鉴权失败（Token 已过期或无效）: "
                            "%s%s", url, status, label)
                raise BangumiAuthError(TOKEN_EXPIRED_READ_HINT) from e
            if status >= 500:
                # 单个 5xx：服务端的问题，别显示成网络错误把用户引去查代理
                log.warning("Bangumi GET %s 服务端错误 %s%s: %s",
                            url, status, label, e)
                raise BangumiError(
                    f"Bangumi 服务端故障（HTTP {status}）—— 与本地网络无关，稍后重试"
                ) from e
            if status == 404:
                # 404 对某些调用是正常结论（未收藏的回查），按 warning 记会刷屏；
                # 真要告警由调用方决定。
                log.debug("Bangumi GET %s 404%s: %s", url, label, e)
                # 保留 requests 原文：inprogress 靠 `"404" in msg` 判断用户名填成了昵称。
                raise BangumiNotFound(str(e)) from e
            log.warning("Bangumi GET %s 失败%s: %s", url, label, e)
            raise BangumiError(str(e)) from e
        except requests.RequestException as e:
            # 连接类故障 → 换成能照着做的提示（原始异常已在上面进日志）
            log.warning("Bangumi GET %s 失败%s: %s", url, label, e)
            raise BangumiError(self._network_hint(e, url)) from e

    def _patch(self, path: str, json: Any = None) -> Any:
        """PATCH 请求（更新类端点用，如章节收藏）。

        **读超时不自动重试**：服务端可能已生效，重发前必须先核对远端
        （见 `bridges/inprogress._UploadWorker`）。
        """
        import requests
        self._require_enabled()
        url = f"{self.api_base}{path}"
        label = self._subject_label(path, {})
        try:
            # 写会话：读超时不重试（见 `_write_session` 的说明）
            resp = self._write_session.patch(
                url, json=json, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json() if resp.content else {}
        except requests.RequestException as e:
            if self._auth_status(e):
                raise self._auth_error("PATCH", url, label, e)
            log.warning("Bangumi PATCH %s 失败%s: %s", url, label, e)
            raise BangumiError(self._network_hint(e, url)) from e

    def _post(self, path: str, json: Any = None, *,
              read_only: bool = False) -> Any:
        """POST 请求。

        `read_only=True` 用于语义是读、方法却是 POST 的端点（搜索）：走读会话、
        允许重试；默认走写会话（读超时 / 5xx 不自动重发）。
        """
        import requests
        self._require_enabled()
        url = f"{self.api_base}{path}"
        # POST 的订阅 ID 在 body / 路径里，这里只处理路径形式（如标记单集已看）
        label = self._subject_label(path, {})
        session = self.session if read_only else self._write_session
        try:
            resp = session.post(url, json=json, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json() if resp.content else {}
        except requests.RequestException as e:
            if self._auth_status(e):
                raise self._auth_error("POST", url, label, e)
            log.warning("Bangumi POST %s 失败%s: %s", url, label, e)
            raise BangumiError(self._network_hint(e, url)) from e

    # 写接口的 401/403 必须和读接口一样归成 `BangumiAuthError`：
    # 混在普通 `BangumiError` 里会被当成网络失败，于是提示"再点一次只补失败的"
    # —— Token 都过期了，点一百次也一样。
    @staticmethod
    def _auth_status(e: Exception) -> bool:
        """这个 HTTP 错误是不是鉴权类的（401/403）。"""
        return getattr(getattr(e, "response", None), "status_code", 0) in (401, 403)

    @staticmethod
    def _auth_error(method: str, url: str, label: str,
                    e: Exception) -> BangumiAuthError:
        """记一条能直接照着做的日志，并造出对应的异常。"""
        log.warning("Bangumi %s %s 鉴权失败（Token 已过期或无效，"
                    "请到设置页重新填写）: %s%s", method, url, label, e)
        return BangumiAuthError(TOKEN_EXPIRED_HINT)

    def _network_hint(self, exc: Exception, url: str) -> str:
        """连接失败的用户可读提示，并补一句"流量到底走没走代理"。

        不点明的话，用户会去反复换节点 —— 而真正的原因常是分流规则把
        `bgm.tv` 判成直连（国内域名），换哪个节点都一样。
        `session.proxies` 为空时要查 `get_environ_proxies`，否则会把
        "用着系统代理"误报成"未走代理"。
        """
        import requests
        hint = describe_connection_error(exc)
        if not hint:
            return str(exc)
        if is_server_side_error(exc):
            # 服务端 5xx：流量已经打通了，别再让用户去查代理/换节点
            return hint
        proxies = dict(self.session.proxies)
        if not proxies:
            try:
                proxies = requests.utils.get_environ_proxies(url) or {}
            except Exception:
                proxies = {}
        addr = proxies.get("https") or proxies.get("http") or ""
        if addr:
            # 去掉 scheme 少占几个字符（状态栏是单行，右端会被省略号截断）
            shown = addr.split("://")[-1]
            hint += f" —— 已走代理 {shown}"
        # 这里只说清"是什么错"，具体怎么配代理交给文档与设置页说明。
        return hint

    # ---------- 业务 ----------
    def search_subjects(self, keyword: str, limit: int = 10) -> list[dict]:
        """POST /v0/search/subjects（type=2 限定动画）。

        返回的每条都带 `infobox`，别名从那里取（见 `extract_aliases`），零额外请求。
        """
        body = {"keyword": keyword, "filter": {"type": [2]}}
        # 搜索是 POST 但语义是读：走读会话，保留读重试
        data = self._post("/v0/search/subjects", json=body, read_only=True)
        if isinstance(data, dict):
            return data.get("data", [])[:limit]
        return []

    def get_subject(self, subject_id: int) -> dict:
        bgm_log.bind_subject(subject_id)
        return self._get(f"/v0/subjects/{subject_id}")

    # ---------- 制作公司（动画制作）----------
    def studio_from_persons(self, subject_id: int) -> str:
        """`GET /v0/subjects/{id}/persons` → 动画制作公司；取不到返回空串。

        infobox 里「动画制作」只有约三分之一的条目有，其余只能从这个端点拿
        （`relation == "动画制作"`，`type=2` 为公司）。多家用 ` / ` 连接。
        """
        try:
            rows = self._get(f"/v0/subjects/{subject_id}/persons")
        except Exception as e:
            # 拉不到不算错误：公司是展示性数据，缺了就缺了（扫描不因此中断）
            log.warning("拉取制作人员失败 subject_id=%s: %s", subject_id, e)
            return ""
        if not isinstance(rows, list):
            return ""
        # 优先取公司（type=2）；只有个人署名时再退回全体
        companies = [
            str(r.get("name") or "").strip()
            for r in rows
            if isinstance(r, dict)
            and str(r.get("relation") or "").strip() in _STUDIO_RELATIONS
            and r.get("type") == 2
        ]
        if not companies:
            companies = [
                str(r.get("name") or "").strip()
                for r in rows
                if isinstance(r, dict)
                and str(r.get("relation") or "").strip() in _STUDIO_RELATIONS
            ]
        labels: list[str] = []
        for name in companies:
            label = studio_label(name)
            if label and label not in labels:
                labels.append(label)
        return " / ".join(labels)

    def studio_for(self, subject: dict, subject_id: int) -> str:
        """条目响应 → 制作公司：先看 infobox（零额外请求），缺了才查 `/persons`。

        结果由调用方写库，之后不再请求。
        """
        studio = extract_studio(subject or {})
        return studio or self.studio_from_persons(subject_id)

    def get_episodes(
        self,
        subject_id: int,
        limit: int = 200,
        include_specials: bool = False,
    ) -> list[dict]:
        """拉取条目集数列表（`GET /v0/episodes?subject_id=`）。

        **别用 `/v0/subjects/{id}/episodes`**：该端点已失效、一律 404，表现为
        集标题退化成文件名、集 ID 为空、无法自动标记看过。

        `include_specials=False` 时只留正片（type 0），便于和本地文件数比对。
        """
        # 绑定 ID ↔ 名称，失败日志里就能看出是哪个动漫（见 utils/bgm_log.py）
        bgm_log.bind_subject(subject_id)
        out: list[dict] = []
        offset = 0
        while len(out) < limit:
            page_size = min(limit - len(out), 100)
            data = self._get(
                "/v0/episodes",
                subject_id=subject_id,
                limit=page_size,
                offset=offset,
            )
            if not isinstance(data, dict):
                break
            page = data.get("data", [])
            if not page:
                break
            out.extend(page)
            if len(page) < page_size:
                break
            offset += page_size

        if not include_specials:
            out = [e for e in out if (e.get("type") or 0) == 0]
        return out[:limit]

    def mark_episode_watched(self, subject_id: int, episode_id: int) -> bool:
        """把一集标记为「看过」（`type=2`）。

        端点与方法以官方 spec 为准：
            PATCH /v0/users/-/collections/{subject_id}/episodes
                  body {"episode_id": [<int>...], "type": 2}
        写成 POST 会得到 404（"路径/方法不存在"，看着却像条目 ID 不对）。
        PATCH 会顺便重算条目完成度。

        **这是写**：读超时后服务端可能已生效，重发前必须先 GET 核对远端
        （见 `bridges/inprogress._UploadWorker.run`）。
        """
        body = {"episode_id": [episode_id], "type": 2}
        self._patch(f"/v0/users/-/collections/{subject_id}/episodes", json=body)
        return True

    def get_collection(self, subject_id: int) -> Optional[dict]:
        """回查该条目在 Bangumi 的收藏记录；**未收藏返回 None**。

        端点：`GET /v0/users/{username}/collections/{subject_id}`

        **GET 必须用真实 username，不能用 `-`**（那条永远 404）；而同一路径的
        POST 恰好相反，只认 `-`（见 set_collection_type）。不能凭"同族接口
        一样"推断。

        "未收藏"就是 404，所以这里吞掉 BangumiNotFound；**其它错误照抛** ——
        否则网络故障会被写成本地快照。
        """
        username = self.resolve_username()
        try:
            data = self._get(
                f"/v0/users/{username}/collections/{int(subject_id)}")
        except BangumiNotFound:
            return None
        return data if isinstance(data, dict) else None

    def set_collection_type(self, subject_id: int, collect_type: int,
                            subject_name: str = "") -> None:
        """设置该条目在 Bangumi 的收藏状态（想看/看过/在看/搁置/抛弃）。

        端点：`POST /v0/users/-/collections/{subject_id}`，body `{"type": 1~5}`。
        条目级是 POST、集级是 PATCH，得按端点各查，不能凭"同族接口一样"推断。
        POST 是幂等的：没收藏就新建，已收藏就更新 type。

        **这里的 `-` 是对的**：同路径 GET 只认真实 username，POST 只认 `-`。

        `subject_id` 是 **Bangumi 条目 ID**（不是本地 subjects.id）。
        `subject_name` 仅用于日志 —— 光看 `bgm=621835` 不知道改的是哪部。
        """
        if collect_type not in COLLECT_TYPE_NAMES:
            raise ValueError(f"非法的收藏状态：{collect_type}")
        body = {"type": int(collect_type)}
        self._post(f"/v0/users/-/collections/{int(subject_id)}", json=body)
        name = COLLECT_TYPE_NAMES.get(collect_type, "?")
        if subject_name:
            log.info("已设置收藏状态：《%s》（bgm=%s）→ %s（%s）",
                     subject_name, subject_id, collect_type, name)
        else:
            log.info("已设置收藏状态：bgm=%s → %s（%s）",
                     subject_id, collect_type, name)

    # ---------- F18：用户在看列表 ----------
    def resolve_username(self) -> str:
        """当前 Token 对应用户的 `username`（路径参数用），进程内缓存。

        **要的是 `username` 不是昵称**（界面上显示的是 `nickname`，拿它请求会 404）。
        先 `/v0/me`、失败退回配置值，都没有就抛错。
        """
        if self._resolved_username:
            return self._resolved_username
        me = self.get_me() or {}
        username = str(me.get("username") or "").strip()
        if not username:
            username = self._configured_username
            if username:
                log.info("未能用 Token 解析 username，改用配置值：%r", username)
        if not username:
            raise BangumiError(
                "无法确定 Bangumi 用户名（Token 无效且设置里没填用户 ID）")
        self._resolved_username = username
        return username

    def get_me(self) -> Optional[dict]:
        """GET /v0/me，用 Token 解析当前用户（未配置 username 时使用）。"""
        try:
            data = self._get("/v0/me")
            return data if isinstance(data, dict) else None
        except BangumiAuthError as e:
            # 401/403：这才是 Token 本身的问题
            log.warning("解析当前用户失败（Token 已过期或无效）: %s", e)
            return None
        except BangumiError as e:
            # 5xx / 连接失败：与 Token 无关，别让用户去重新生成
            log.warning("获取当前用户失败（未能验证 Token，与 Token 无关）: %s", e)
            return None

    def get_user_collections(
        self,
        username: str,
        subject_type: int = SUBJECT_TYPE_ANIME,
        collect_type: Optional[int] = COLLECT_TYPE_DOING,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """GET /v0/users/{username}/collections。

        默认「动画 + 在看」。`collect_type=None` 时不传 `type`，即全部收藏状态
        —— requests 编码查询串时会丢弃值为 `None` 的参数，直接透传即可。
        """
        if not username:
            raise BangumiError("未配置 Bangumi 用户名，且无法从 Token 解析")
        data = self._get(
            f"/v0/users/{username}/collections",
            subject_type=subject_type,
            type=collect_type,
            limit=limit,
            offset=offset,
        )
        if isinstance(data, dict):
            return data.get("data", [])
        if isinstance(data, list):
            return data
        return []

    def iter_user_collections(
        self,
        username: str,
        subject_type: int = SUBJECT_TYPE_ANIME,
        collect_type: Optional[int] = COLLECT_TYPE_DOING,
        page_size: int = 50,
        max_items: int = 500,
    ) -> list[dict]:
        """分页拉取收藏（带 max_items 上限保护）。

        `collect_type=None` 时各状态共用这个额度，触顶会静默截断，
        所以记一条 warning，免得"收藏变少了"无声发生。
        """
        out: list[dict] = []
        offset = 0
        truncated = False
        while len(out) < max_items:
            page = self.get_user_collections(
                username, subject_type, collect_type, page_size, offset
            )
            if not page:
                break
            out.extend(page)
            if len(page) < page_size:
                break                      # 已翻到底
            offset += page_size
        else:
            # 循环因 len(out) >= max_items 退出，且上一页是满的 —— 说明
            # 后面还有数据没取
            truncated = True
        if truncated:
            log.warning("收藏分页达到上限 %s 条，尾部条目被截断"
                        "（collect_type=%s）", max_items, collect_type)
            out = out[:max_items]
        return out

    # ---------- F20：集级观看记录 ----------
    def get_subject_episode_collections(
        self,
        subject_id: int,
        episode_type: Optional[int] = 0,
        limit: int = 500,
    ) -> list[dict]:
        """拉取某条目下**当前用户**的逐集收藏状态。

        端点：`GET /v0/users/-/collections/{subject_id}/episodes`（`-` = 当前用户）。

        `episode_type` 0=正片、1=SP、2=OP…，**传 None 表示不筛选**。默认只取
        正片，避免 OP/ED 混进观看记录；上传前核对远端时要传 None，否则
        待传清单里的 SP 会被漏掉、导致重复标记。

        每项含 `episode` / `type` / `updated_at`（Unix 秒）。`updated_at`
        缺失时由调用方退回收藏级时间（见 bridges/inprogress.py）。
        """
        out: list[dict] = []
        offset = 0
        while len(out) < limit:
            page_size = min(limit - len(out), 100)
            params: dict[str, Any] = {"limit": page_size, "offset": offset}
            if episode_type is not None:
                params["episode_type"] = episode_type
            data = self._get(
                f"/v0/users/-/collections/{subject_id}/episodes", **params)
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
