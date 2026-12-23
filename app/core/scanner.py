"""媒体库扫描 + Bangumi 匹配。

递归下探到叶子目录（纯容器不产出条目），多候选关键词打分择优（见 matcher.py），
SP/OVA 等附属内容归入所属季并排在正片之后；manual 且已匹配的条目不覆盖 bangumi_id。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import Signal

from app.core.bangumi_api import (
    BangumiClient,
    BangumiError,
    extract_air_date,
    extract_rank,
    extract_score,
)
from app.core.database import Database, Episode
from app.core.matcher import (
    SubjectMatcher, extract_part, extract_season, is_extra_dir, is_movie_like,
    is_noise_dir,
)
from app.utils import bgm_log
from app.utils.cover_cache import download as download_cover
from app.utils.qt_thread import NamedThread

log = logging.getLogger(__name__)

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".rmvb", ".ts", ".flv", ".mov", ".wmv"}


# 括号块（[] 【】 () （）），由 _strip_bracket_blocks 判断内部是否为噪声
_BRACKET_BLOCK_RE = re.compile(r"[\[【(（]([^\[\]【】()（）]*)[\]】)）]")

# 中日文汉字（用于判断目录名是否携带作品名信息）
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 无信息占位目录名（「新建文件夹」/「New Folder」）：透明穿透，不参与关键词。
_JUNK_DIR_RE = re.compile(
    r"(?i)^\s*(新建文件夹|新建目录|未命名文件夹|未命名|new\s*folder|untitled(\s*folder)?)\s*$"
)


def is_junk_dir(name: str) -> bool:
    """目录名是否为无信息的占位名（「新建文件夹」等）。"""
    return bool(_JUNK_DIR_RE.match(name or ""))

# 常见发布组/字幕组/画质/字幕语言用词（用于判断括号内容是否为噪声）
_NOISE_OUTER_RE = re.compile(
    r"(?i)(字幕组|发布组|压制|招募|rip|raw|fps|bit|hevc|avc|aac|flac|mkv|mp4|"
    r"1080|720|2160|4k|web|bd|tv|chs|cht|gb|big5|jp|sc|tc|"
    r"简体|繁体|简繁|繁體|内嵌|外挂|外掛|中字|日配|国配|双语|雙語|"
    r"合集|完全版|无修|無修|简日|繁日)",
)

# 符号分隔符：统一替换为空格（「86 -不存在的战区-」「Fate/strange Fake」等）
_SYMBOL_SEP_RE = re.compile(r"[/／\\：:；;、，,．・·〜～~｜|—–=＋+＆&！!？?。\u3000\s]+")

# 通用词（季数/形态说法，单独出现时不含作品名信息，见 _is_season_only）
_GENERIC_ONLY_RE = re.compile(
    r"(?i)^(season|part|movie|the\s*movie|剧场版|劇場版|电影|電影|"
    r"ova|oad|sp|特别篇|特別篇|总集篇|總集篇|合集|全集|complete)$"
)

# 纯季数/篇章标记（「第X部分」必须排在「第X部」前，否则「第二部」会被吃掉只剩「分」）
_SEASON_ONLY_RE = re.compile(
    r"第[一二三四五六七八九十\d]+部分"
    r"|第[一二三四五六七八九十\d]+(?:季|部(?!分))"
    r"|Season\s*\d+"
    r"|(?<![A-Za-z])S\d{1,2}(?![A-Za-z])"
    r"|\d+(?:st|nd|rd|th)\s*Season"
    r"|Part\s*\d+"
    r"|(?<![A-Za-z])(?:III|IV|IX|VIII|VII|VI|II)(?![A-Za-z])",
    re.IGNORECASE,
)

# 集数区间标记（如 01-23、48.5-72），不用 \b（点号会让边界失效）
_EP_RANGE_RE = re.compile(r"(?<!\d)\d{1,3}(?:\.\d+)?\s*[-~～]\s*\d{1,3}(?:\.\d+)?(?!\d)")

# 孤立的四位数（年份、1080 等画质残留）；短数字（0/00/86/2）可能是作品名，必须保留。
_STANDALONE_NUM_RE = re.compile(r"(?<![\w.])\d{4}(?:\.\d{1,2})?(?![\w.])")

# 拉丁文长片段阈值：超过则截断（目录名常带罗马字副标题/制作组信息）
_LATIN_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'\.\-]*(?:\s+[A-Za-z][A-Za-z0-9'\.\-]*)*")
MAX_LATIN_RUN = 24
# 单个拉丁词（用于「中文优先」时判断保留还是丢弃）
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")

# 递归下探的最大深度（防止异常目录结构导致无限递归）
MAX_DEPTH = 4
# 视频数量与 Bangumi 总集数的容忍差
EP_TOLERANCE = 3


def _trim_latin_runs(text: str) -> str:
    """清洗中英混排目录名：含 ≥2 个中文字符时中文优先，否则截断过长拉丁片段。"""
    has_cjk = len(re.findall(r"[\u4e00-\u9fff]", text)) >= 2
    if has_cjk:
        # 单个拉丁词通常是作品名的一部分（如「机动战士高达 GQuuuuuuX」），
        # 多词才是罗马音副标题。
        latin_words = _LATIN_WORD_RE.findall(text)
        lone_latin = latin_words[0] if len(latin_words) == 1 else ""
        # 保留开头的短拉丁词（Re：从零开始、86 -不存在的战区-），中间/结尾的碎片丢弃
        head_match = re.match(r"^([A-Za-z]{1,4})\b", text.strip())
        head_word = head_match.group(1) if head_match else ""

        # 紧贴数字的短拉丁词也保留（Lv2 / S2 / No.1 是作品名的一部分）
        glued_words = {
            m.group(1)
            for m in re.finditer(r"(?<![A-Za-z])([A-Za-z]{1,4})(?=\d)", text)
        }

        def _keep_short(m: re.Match) -> str:
            """保留需要保留的拉丁词，其余替换为空格。"""
            word = m.group(0)
            if (head_word and word == head_word) or word in glued_words:
                return word
            if lone_latin and word == lone_latin:
                return word
            return " "

        kept = _LATIN_WORD_RE.sub(_keep_short, text)
        # 保留带数字的英文季数标记（Season 3 / Part 2），孤立词不保留
        extras: list[str] = []
        for m in re.finditer(r"(?i)\b(Season|Part)\s*(\d+)", text):
            extras.append(f"{m.group(1).capitalize()} {m.group(2)}")
        for m in re.finditer(r"(?i)\b(\d+)(?:st|nd|rd|th)\s+Season\b", text):
            extras.append(f"Season {m.group(1)}")
        # 短季数标记 S1/S02：主串已含则不再追加，避免「鬼灭之刃 S3 S3」
        for m in re.finditer(r"(?i)(?<![A-Za-z])S(\d{1,2})(?![A-Za-z])", text):
            if m.group(0) not in kept:
                extras.append(m.group(0))
        # 去重保序
        seen_x: set[str] = set()
        extras = [x for x in extras if not (x.lower() in seen_x or seen_x.add(x.lower()))]
        kept = re.sub(r"\s+", " ", kept).strip()
        # 收尾：清掉孤立标点与孤立四位数
        kept = re.sub(r"[\-~～—–!！?？.。]{1,3}", " ", kept)
        kept = re.sub(r"(?<![\w.])\d{4}(?![\w.])", " ", kept)
        kept = re.sub(r"\s+", " ", kept).strip(" -_·・,，、:：")
        if extras:
            kept = f"{kept} {' '.join(extras)}".strip()
        return kept or text

    def _cut(m: re.Match) -> str:
        """截断过长的拉丁片段（按词边界）。"""
        run = m.group(0).strip()
        if len(run) <= MAX_LATIN_RUN:
            return run
        head = run[:MAX_LATIN_RUN]
        if " " in head:
            head = head.rsplit(" ", 1)[0]
        return head

    return _LATIN_RUN_RE.sub(_cut, text)


def _stem_of(name: str) -> str:
    """取文件名主干，但不把作品名里的斜杠当路径分隔符。"""
    if re.search(r"[\\/]", name) and not re.search(r"[\\]", name):
        # 只含正斜杠：首段是盘符或常见目录词才当路径
        first = name.split("/", 1)[0]
        if re.fullmatch(r"[A-Za-z]:", first) or first in ("", "."):
            return Path(name).stem
        # 否则视为作品名：仅去掉结尾的扩展名
        return re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)
    if re.search(r"[\\]", name):
        return Path(name).stem          # 真正的 Windows 路径
    # 纯名字只去掉形如扩展名的尾巴，不能整段 Path().stem（目录名里的点会被当扩展名）
    return re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)


def clean_title(name: str) -> str:
    """清洗文件夹/文件名并提取搜索关键词；必须先去掉完整括号块，否则区间数字处理会破坏括号配对。"""
    s = _stem_of(name)

    s = _strip_bracket_blocks(s)
    s = _SYMBOL_SEP_RE.sub(" ", s)
    s = _EP_RANGE_RE.sub(" ", s)
    s = _STANDALONE_NUM_RE.sub(" ", s)
    s = _trim_latin_runs(s)
    s = re.sub(r"\s*[-~～]\s*$", "", s)
    s = re.sub(r"^\s*[-~～]\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip(" -_.·・,，")
    return s


def _strip_bracket_blocks(text: str) -> str:
    """去掉噪声括号块，但保留「括号本身就是作品名」的情况。"""
    def _repl(m: re.Match) -> str:
        """括号块替换：像作品名的保留内容，否则丢弃。"""
        inner = m.group(1).strip()
        if not inner:
            return " "
        # 括号内像"作品名"（含中文且长度≥2，且不含常见噪声词）→ 保留内容
        if re.search(r"[\u4e00-\u9fff]{2,}", inner) and not _is_noise_word(inner):
            return f" {inner} "
        return " "

    return _BRACKET_BLOCK_RE.sub(_repl, text)


def _is_noise_word(text: str) -> bool:
    """判断括号内容是否为发布组/画质等噪声。"""
    if _NOISE_OUTER_RE.search(text):
        return True
    # 纯拉丁/数字且较短 → 多为发布组名（如 Sakurato、LoliHouse、KTXP）
    stripped = re.sub(r"[\s\-_&+0-9]", "", text)
    if stripped and re.fullmatch(r"[A-Za-z]+", stripped) and len(stripped) <= 14:
        return True
    # 字幕组/发布组常见后缀（如「喵萌奶茶屋」「桜都字幕组」）
    if re.search(r"(字幕组|奶茶屋|压制组|汉化组|发布组|搬运|字幕社|字幕組|動畫|动漫之家)$", text):
        return True
    return False


# ---- 集数序号提取 ----
# 「第01話」「第 1 集」「第3回」
_EP_CN_RE = re.compile(r"第\s*(\d+(?:\.\d+)?)\s*[话集回話]")
# 「EP01」「E01」（要求前面不是字母，避免命中 MAD 里的随机串）
_EP_EN_RE = re.compile(r"(?i)\bE[P]?\s*0*(\d+(?:\.\d+)?)\b")

# 完结标记（可拼进各集数正则）：END / FIN / 完 / 終 / 终；否则 [66END] 解析不出集号。
_EP_END_MARK = r"(?:\s*(?:END|FIN|完|終|终))?"

# 以数字结尾（01.mkv、- 01、[01]）；(?<!\d) 保证 12.mkv 不被切成 2
_EP_TAIL_RE = re.compile(
    r"(?<!\d)0*(\d+(?:\.\d+)?)(?:v\d+)?" + _EP_END_MARK + r"\s*$",
    re.IGNORECASE)
# 纯数字括号块 [01] / [01v2] / [66END]；括号内必须只有集数，否则会抠出画质参数
_EP_BRACKET_RE = re.compile(
    r"[\[【(（]\s*0*(\d+(?:\.\d+)?)(?:v\d+)?\s*" + _EP_END_MARK + r"\s*[\]】)）]",
    re.IGNORECASE)
# 括号里的双集号 [01_73]：本季第 1 集 / 全系列第 73 集，两个号都当候选由官方集数表挑
_EP_BRACKET_PAIR_RE = re.compile(
    r"[\[【(（]\s*0*(\d+(?:\.\d+)?)\s*[_／/\-]\s*0*(\d+(?:\.\d+)?)"
    r"\s*(?:v\d+)?\s*[\]】)）]",
    re.IGNORECASE)
# 分隔符后的集号（Title - 01；破折号后必须有空白，避免把发布组名里的数字当集号）
_EP_SEP_RE = re.compile(
    r"[-–—]\s+0*(\d+(?:\.\d+)?)(?:v\d+)?" + _EP_END_MARK + r"(?![\w.])",
    re.IGNORECASE)
# 独立数字（前后都不是字母数字）
_EP_MID_RE = re.compile(
    r"(?<![\w.])0*(\d+(?:\.\d+)?)(?:v\d+)?" + _EP_END_MARK + r"(?![\w.])",
    re.IGNORECASE)

# 「Season 2 / S2 / 第2季」的前缀：紧邻前缀的数字是季数不是集号
_SEASON_PREFIX_RE = re.compile(
    r"(?i)(?:\bS(?:eason)?\s*$|第\s*$|\b\d+(?:st|nd|rd|th)\s+season\s*$)")
# 同上，处理 2nd Season 这类序数后缀
_SEASON_SUFFIX_RE = re.compile(r"(?i)^\s*(?:st|nd|rd|th)\s+season\b")

# 括号块集数的可信度上限（挡掉 (2021)、[1080] 这类年份/画质）
_EP_BRACKET_MAX = 199.5

# 附属内容关键词：命中即视为「非正片」，不参与集数编号（仅按文件名匹配）
EXTRA_FILE_PATTERNS = [
    # NCOP / NCED / OP / ED（无字幕版）
    r"(?i)\bNC(OP|ED)\d*\b",
    r"(?i)\bOP\s*\d*\b(?![a-z])",
    r"(?i)\bED\s*\d*\b(?![a-z])",
    # 预告 / 宣传
    r"预告", r"(?i)\bWEB予告\b", r"予告", r"(?i)\bTrailers?\b",
    r"(?i)\bPreviews?\b", r"(?i)\bTeasers?\b", r"宣传影像", r"(?i)\bPV\s*\d*\b",
    r"(?i)\bCM\s*\d*\b", r"劇中ゲーム", r"剧中游戏",
    # 菜单 / 特典 / 花絮 / 舞台挨拶
    # Menu 不能用 \bMenu\b（[Menu01_1] 无词边界），改为只要求左侧不是字母数字
    r"(?i)(?<![a-z0-9])Menu",
    r"特典", r"花絮", r"访谈", r"舞台挨拶", r"舞台问候",
    r"(?i)\bMaking\b", r"(?i)\bInterview\b",
    # 音声特典 / 评论音轨
    r"音声特典", r"(?i)\bAudio\s*Comment",
]


# ---- 附加内容（SP / OVA / NCOP / Menu / 特典…）识别 ----
# 必须在正片解析之前判定，否则 SP05 里的 05 会被当集数。
_EXTRA_RE = re.compile(
    r"(?i)(?<![a-z0-9])"
    r"(?P<kind>"
    r"SP|OVA|OAD|EX|"                       # 英文缩写
    r"NC(?:OP|ED)|"                         # NCOP / NCED（无字幕 OP/ED）
    r"WEB予告|予告|预告|PV|CM|Trailer|Preview|Teaser|"
    r"音声特典|映像特典|特典|番外篇|番外|花絮|访谈|"
    r"Menu|菜单|舞台挨拶|舞台问候|宣传影像|劇中ゲーム|剧中游戏|"
    r"Making|Interview"
    r")"
    # 右侧不能再跟字母（否则 [Spy Room] 的 Sp 会命中 SP）
    r"(?![A-Za-z])"
    # 分隔符必须写进每个分支内部：共享的可选分隔符会先吃掉 Menu-A 的 -，字母分支永远轮不到
    r"(?P<num>"
    r"[\s#\-_]*(?:Vol\.?\s*)[\s#\-_]*\d{1,3}(?:[._\-]\d{1,2})*"  # Vol 分支
    r"|[\s#\-_]*\d{1,3}(?:[._\-]\d{1,2})*"                       # 01 / 01_1 / 01-2
    r"|[\s#\-_]*\-[A-Za-z](?![A-Za-z0-9])"                       # Menu-A 的 -A
    r")?"                                                        # 后面不能再跟字母数字，防 "Menu Disc"
)

# "单词型"关键词统一首字母大写（menu → Menu）；缩写型全大写，见 extract_extra_index。
_WORD_KINDS = ("menu", "making", "trailer", "preview", "teaser", "interview")


def extract_extra_index(name: str) -> Optional[str]:
    """从文件名提取附加内容显示标签（如 SP01 / OVA2 / Menu），非附加内容返回 None。

    Returns:
        标签（缩写全大写、单词型首字母大写）；无序号时只返回裸关键词。
    """
    stem = Path(name).stem
    m = _EXTRA_RE.search(stem)
    if not m:
        return None
    kind = m.group("kind")
    low = kind.lower()
    if low in _WORD_KINDS:
        kind = low.capitalize()              # menu/MENU → Menu
    elif kind.isascii() and kind.islower():
        kind = kind.upper()                  # sp01 → SP01
    # 剥掉分支自带分隔符与 Vol. 前缀；字母分卷的 -A 保留前导 -
    num = re.sub(r"(?i)^vol\.?\s*", "",
                 (m.group("num") or "").lstrip(" \t#"))
    # 标签 = 关键词 + 序号（保留前导零）
    return f"{kind}{num}" if num else kind


def extra_sort_index(label: str, pos: int, main_max: float) -> float:
    """返回附加内容的排序值，排在正片之后；用 pos 而非标签序号避免 SP1/OVA1 撞号。"""
    return main_max + 1000 + pos


def is_extra_file(name: str) -> bool:
    """文件名是否为附属内容（预告/菜单/NCOP/PV 等），不参与正片集数编号。"""
    stem = Path(name).stem if ("." in name and "\\" not in name) else name
    return any(re.search(p, stem) for p in EXTRA_FILE_PATTERNS)


def extract_ep_candidates(name: str) -> list[float]:
    """从文件名提取全部集数候选，按可信度从高到低排列。

    层级：第X话/集/回 > EP01/E01 > 数字结尾 > 纯数字括号块/双集号 >
    分隔符后集号 > 独立数字；附属内容直接返回空列表。
    """
    stem = Path(name).stem
    cands: list[float] = []

    # 第X话/集/回可信度最高，直接定案
    m = _EP_CN_RE.search(stem)
    if m:
        return [float(m.group(1))]

    if is_extra_file(stem):
        return []

    m = _EP_EN_RE.search(stem)
    if m:
        return [float(m.group(1))]

    m = _EP_TAIL_RE.search(stem)
    if m:
        cands.append(float(m.group(1)))

    for m in _EP_BRACKET_RE.finditer(stem):
        val = float(m.group(1))
        if val <= _EP_BRACKET_MAX:
            cands.append(val)

    for m in _EP_BRACKET_PAIR_RE.finditer(stem):
        for g in (1, 2):
            val = float(m.group(g))
            if val <= _EP_BRACKET_MAX:
                cands.append(val)

    # 分隔符后的集号必须排在独立数字之前，否则季号（Nouka 2）会排在真集号（- 01）前
    for m in _EP_SEP_RE.finditer(stem):
        cands.append(float(m.group(1)))

    for m in _EP_MID_RE.finditer(stem):
        before = stem[:m.start()]
        after = stem[m.end():]
        if _SEASON_PREFIX_RE.search(before):
            continue
        if _SEASON_SUFFIX_RE.match(after):
            continue
        cands.append(float(m.group(1)))

    return cands


def extract_ep_index(name: str) -> Optional[float]:
    """单一集号（旧接口）：取最高可信度候选；新代码用 extract_ep_candidates + _pick_ep_index。"""
    cands = extract_ep_candidates(name)
    return cands[0] if cands else None


def _pick_ep_index(
    candidates: list[float], ep_map: dict[float, dict]
) -> Optional[float]:
    """从候选集号里挑真集数：优先能对上官方集数表的，否则退回最高可信度候选。"""
    if not candidates:
        return None
    for c in candidates:
        if c in ep_map:
            return c
    return candidates[0]


def _align_by_order(
    main_videos: list[tuple[float, Path]],
    ep_map: dict[float, dict],
    number_matched: bool,
) -> tuple[list[tuple[float, Path]], bool]:
    """官方集数与本地序号全不匹配但数量一致时，按顺序配对并改用官方序号。

    Returns:
        (配对后的列表, 是否发生按顺序配对)；部分命中（少数 SP 例外）不触发。
    """
    if not ep_map or number_matched:
        return main_videos, False
    if not main_videos or len(main_videos) != len(ep_map):
        return main_videos, False
    by_sort = sorted(ep_map.items())
    return [
        (sort_key, video)
        for (sort_key, _bgm), (_local_idx, video) in zip(by_sort, main_videos)
    ], True


def is_season_like(name: str, season_mode: str = "cn") -> bool:
    """判断目录名是否像季数/篇章而非系列名（决定下探时是否继承父级系列名）。"""
    cleaned = clean_title(name)
    if not cleaned:
        return True
    if extract_season(cleaned, season_mode) is not None:
        return True
    if is_movie_like(cleaned):
        return True
    if re.fullmatch(r"[\d\-~\s]+[话集]?", cleaned):
        return True
    if re.search(r"[篇编章]$", cleaned) and len(cleaned) <= 12:
        return True
    return False


def _videos_in(directory: Path, recursive: bool = False) -> list[Path]:
    """目录下的视频文件（recursive=True 时含子目录）。"""
    if not directory.is_dir():
        return []
    it = directory.rglob("*") if recursive else directory.iterdir()
    out: list[Path] = []
    for p in it:
        try:
            if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
                out.append(p)
        except OSError:
            continue
    return sorted(out)


@dataclass
class ScanCandidate:
    """一条待匹配的本地条目。"""

    folder_path: Path
    video_files: list[Path]
    keywords: list[str] = field(default_factory=list)   # 多候选，按优先级排列
    # 兜底关键词：具体候选全没匹配上时才用
    fallback_keywords: list[str] = field(default_factory=list)
    series_name: str = ""                               # 所属系列（用于聚合展示）
    bangumi_name: str = ""                              # 匹配到的 Bangumi 名称（日志用）

    @property
    def primary_keyword(self) -> str:
        """首选关键词。"""
        return self.keywords[0] if self.keywords else ""

    @property
    def display_name(self) -> str:
        """本地展示名：清洗后的「系列名 + 当前层次名」，用于 pending 占位标题。"""
        current = clean_title(self.folder_path.name)
        if self.series_name and self.folder_path.name != self.series_name:
            if current and current not in self.series_name:
                return f"{self.series_name} {current}"
            if not current:
                # 打包层：用原始目录名（截断）保证可区分
                raw = self.folder_path.name
                return f"{self.series_name} [{raw[:40]}]"
            return self.series_name
        return current or self.folder_path.name


class ScanWorker(NamedThread):
    """后台扫描线程。"""

    progress_changed = Signal(int, int)        # current, total
    item_matched = Signal(int, str)            # subject_id, name
    log_message = Signal(str)
    finished_ok = Signal()
    failed = Signal(str)
    # 某条目的联网匹配失败：(名称, 原因摘要)；与 failed 区分（扫描本身没挂）
    match_failed = Signal(str, str)
    # 匹配失败但已有 Bangumi 匹配被保留：(名称, 原因)；不计入待确认
    match_kept = Signal(str, str)
    # 因连续网络失败提前中止：(已处理, 总数, 原因)；剩余条目已按 pending 入库
    aborted = Signal(int, int, str)
    # 某条目被写成待确认：(名称, 原因)；计数走信号而非日志文本
    item_pending = Signal(str, str)

    def __init__(
        self,
        library_paths: Iterable[Path],
        api: BangumiClient,
        db: Database,
        season_mode: str = "cn",
        season_display: str = "flat",
        accept_score: int = 60,
        accept_gap: int = 20,
        align_by_order: bool = True,
        only_folder: Optional[Path] = None,
        extra_show: bool = True,
        extra_numbering: bool = True,
        no_match: bool = False,
    ) -> None:
        """初始化扫描任务。"""
        super().__init__()
        self.library_paths = [Path(p) for p in library_paths]
        self.api = api
        self.db = db
        # 不做 Bangumi 匹配（Bangumi 关闭或取消勾选）：跳过全部网络搜索
        self.no_match = no_match
        # 本次扫描新建/更新的 subject_id，供桥接层在 finished_ok 时读取
        self.created_subject_ids: list[int] = []
        # 附加内容是否入库；关闭时直接剔除（不识别也不落兜底桶）
        self.extra_show = extra_show
        # 附加内容独立编号（SP01/OVA01/NCOP3…）；仅 extra_show 打开时有效
        self.extra_numbering = extra_numbering
        # 单目录重扫：只处理该目录，其余流程与全扫一致
        self.only_folder = Path(only_folder) if only_folder else None
        self.season_mode = season_mode
        self.season_display = season_display
        # 官方序号对不上但数量一致时是否允许按顺序兜底配对
        self.align_by_order = align_by_order
        self.matcher = SubjectMatcher(
            api, season_mode=season_mode, accept_score=accept_score
        )
        self.matcher.accept_gap = accept_gap
        # 连续多少个条目因网络/接口失败就中止整轮（成功或确实没匹配到都归零）
        self._max_network_failures = 3
        self._network_fail_streak = 0

    def run(self) -> None:
        """执行扫描并发出 finished_ok 或 failed。"""
        try:
            self._run()
            self.finished_ok.emit()
        except Exception as e:
            log.exception("扫描失败")
            self.failed.emit(str(e))

    def _run(self) -> None:
        """遍历候选并逐个处理。"""
        candidates = list(self._collect_candidates())
        total = len(candidates)
        if total == 0:
            self.log_message.emit("未发现任何视频文件")
            return
        self.log_message.emit(f"共发现 {total} 个条目，开始匹配…")

        for i, cand in enumerate(candidates, 1):
            self.progress_changed.emit(i, total)
            self.log_message.emit(f"[{i}/{total}] {cand.display_name}")
            # 绑定当前动漫名：Bangumi 请求失败的日志会带上「哪个动漫」
            bgm_log.set_current_name(cand.display_name)
            try:
                self._process(cand)
            except BangumiError as e:
                log.warning("匹配失败 %s err=%s", cand.folder_path, e)
                self.log_message.emit(f"  Bangumi 错误：{e}")
                self._write_pending(cand, reason=f"API 错误：{e}")
                self._network_fail_streak += 1
            except Exception as e:
                log.exception("处理失败 %s", cand.folder_path)
                self.log_message.emit(f"  处理失败：{e}")

            # 连续网络失败即中止：剩余条目按 pending 入库，联网后重扫补全
            if self._network_fail_streak >= self._max_network_failures:
                rest = candidates[i:]
                for rest_cand in rest:
                    self._write_pending(
                        rest_cand, reason="扫描中止：网络不通")
                reason = (f"连续 {self._network_fail_streak} 个条目联网失败"
                          f"（疑似断网或需要代理）")
                log.warning("扫描中止：%s；剩余 %s 个条目已先存为待确认",
                            reason, len(rest))
                self.aborted.emit(i, total, reason)
                return

    # ========== 一、目录遍历（递归下探） ==========
    def _collect_candidates(self) -> Iterable[ScanCandidate]:
        """收集待扫描候选（全量遍历或单目录重扫）。"""
        # 单目录重扫：直接以目标目录为根（不要求它是媒体库子目录）
        if self.only_folder is not None:
            folder = self.only_folder
            if not folder.exists():
                log.warning("单条目扫描：目录不存在 %s", folder)
                return
            if folder.is_file():
                # 根目录散落文件的条目：folder_path 是父目录，实际文件是它本身
                yield ScanCandidate(
                    folder_path=folder.parent,
                    video_files=[folder],
                    keywords=[clean_title(folder.stem)],
                    series_name="",
                )
                return
            # 复算祖先上下文，保证单扫与全扫得到相同的关键词
            series_name, title_hint, season_hint, depth = self._ancestor_state(folder)
            yield from self._walk(folder, series_name, depth,
                                  title_hint, season_hint)
            return

        for root in self.library_paths:
            if not root.exists():
                log.warning("根目录不存在：%s", root)
                continue
            for child in sorted(root.iterdir()):
                if child.is_dir():
                    yield from self._walk(child, series_name="", depth=0)
                elif child.is_file() and child.suffix.lower() in VIDEO_EXTS:
                    # 根目录散落文件：剧场版单文件
                    kw = clean_title(child.stem)
                    yield ScanCandidate(
                        folder_path=child.parent,
                        video_files=[child],
                        keywords=[kw],
                        series_name="",
                    )

    def _descend_state(
        self,
        directory: Path,
        series_name: str,
        title_hint: str,
        season_hint: Optional[int],
    ) -> tuple[str, str, Optional[int]]:
        """进入 directory 这一层时，三个向下传递的状态如何变化（_walk 与 _ancestor_state 共用）。"""
        # 系列名：像季数/篇章或清洗后为空 → 沿用上层；否则自己是系列名
        dir_clean = clean_title(directory.name)
        if is_season_like(directory.name, self.season_mode) or not dir_clean:
            next_series = series_name
        else:
            next_series = series_name or directory.name

        # title_hint 取离叶子最近、像作品名的目录名（与 series_name 不同，别合并）
        if dir_clean and _CJK_RE.search(dir_clean) \
                and not is_junk_dir(directory.name) \
                and not is_season_like(directory.name, self.season_mode) \
                and not is_noise_dir(directory.name):
            next_title_hint = dir_clean
        else:
            next_title_hint = title_hint

        # season_hint：目录名里的季数一路带到叶子
        anc_season = extract_season(directory.name, self.season_mode)
        next_season_hint = anc_season if anc_season is not None else season_hint
        return next_series, next_title_hint, next_season_hint

    def _ancestor_state(
        self, folder: Path
    ) -> tuple[str, str, Optional[int], int]:
        """单条目重扫时复算从媒体库根到 folder 父级的传递状态。

        Returns:
            (series_name, title_hint, season_hint, depth)；不在媒体库下时退回旧行为。
        """
        for root in self.library_paths:
            try:
                parts = folder.relative_to(root).parts
            except ValueError:
                continue
            series_name, title_hint, season_hint = "", "", None
            cur = root
            # 走到 folder 的父级为止，folder 自己的层由 _walk 处理
            for name in parts[:-1]:
                cur = cur / name
                series_name, title_hint, season_hint = self._descend_state(
                    cur, series_name, title_hint, season_hint)
            # 深度要和全库扫描一致：媒体库根的直接子目录是 depth=0
            return series_name, title_hint, season_hint, max(0, len(parts) - 1)
        # 兜底：目录名像季数时父目录名就是系列名
        parent_hint = ""
        if is_season_like(folder.name, self.season_mode):
            parent_hint = clean_title(folder.parent.name)
            if is_noise_dir(folder.parent.name):
                parent_hint = ""
        return parent_hint, "", None, 0

    def _walk(
        self,
        directory: Path,
        series_name: str,
        depth: int,
        title_hint: str = "",
        season_hint: Optional[int] = None,
    ) -> Iterable[ScanCandidate]:
        """递归下探，只在叶子目录产出条目；title_hint / season_hint 在上层说不清信息时兜底。"""
        if depth > MAX_DEPTH or is_noise_dir(directory.name):
            return

        direct_videos = _videos_in(directory, recursive=False)

        # 分类子目录
        sub_dirs: list[Path] = []
        extra_dirs: list[Path] = []      # SP/OVA 等附属内容
        junk_dirs: list[Path] = []       # 「新建文件夹」这类无信息占位层
        try:
            for sub in sorted(directory.iterdir()):
                if not sub.is_dir():
                    continue
                # 附属内容：不下探，视频并入父条目
                if is_extra_dir(sub.name):
                    extra_dirs.append(sub)
                    continue
                # 占位层并入本层，不成为独立条目；判定须在 sub_dirs 之前
                if is_junk_dir(sub.name):
                    junk_dirs.append(sub)
                    continue
                # 含视频（含深层）才算有效子目录
                if _videos_in(sub, recursive=True):
                    sub_dirs.append(sub)
        except OSError as e:
            log.warning("读取目录失败 %s: %s", directory, e)
            return

        # 附属内容 / 占位层目录里的视频也并入本层
        extra_videos: list[Path] = []
        for ed in extra_dirs + junk_dirs:
            extra_videos.extend(_videos_in(ed, recursive=True))

        all_videos = direct_videos + extra_videos

        next_series, next_title_hint, next_season_hint = self._descend_state(
            directory, series_name, title_hint, season_hint)

        # --- 情况 A：纯容器（无直接视频，只有子目录）→ 继续下探，不产出 ---
        if not all_videos and sub_dirs:
            for sub in sub_dirs:
                yield from self._walk(sub, next_series, depth + 1,
                                      next_title_hint, next_season_hint)
            return

        # --- 情况 B：叶子目录 → 产出条目 ---
        if all_videos:
            kw_list, fallback_kws = self._build_keywords(
                directory, series_name, title_hint, season_hint)
            yield ScanCandidate(
                folder_path=directory,
                video_files=all_videos,
                keywords=kw_list,
                fallback_keywords=fallback_kws,
                series_name=series_name,
            )

        # --- 情况 C：既有视频又有子目录 → 子目录各自继续 ---
        if sub_dirs:
            for sub in sub_dirs:
                yield from self._walk(sub, next_series, depth + 1,
                                      next_title_hint, next_season_hint)

    def _build_keywords(
        self,
        directory: Path,
        series_name: str,
        title_hint: str = "",
        season_hint: Optional[int] = None,
    ) -> tuple[list[str], list[str]]:
        """生成多候选搜索关键词。

        Returns:
            (具体候选, 兜底候选)；兜底候选（裸系列名）仅在具体候选全未命中时才用。
        """
        current = clean_title(directory.name)
        if is_junk_dir(directory.name):
            # 占位目录名不含作品信息，绝不能进关键词（_walk 已并入父层，这里只是兜底）。
            current = ""
        keywords: list[str] = []
        fallbacks: list[str] = []
        parent = clean_title(series_name) if series_name else ""

        # 打包层（清洗后为空）：从原始目录名提取可用信息，如
        # 「[KTXP][Dungeon_..._Familia_Myth_II][01-12]」→「Familia Myth II」
        if not current:
            current = self._extract_from_packed(directory.name)

        if current and parent and not _CJK_RE.search(current):
            packed = self._packed_season(directory.name)
            if packed and packed != current:
                keywords.append(f"{parent} {packed}")

        if (season_hint is not None and season_hint >= 2 and parent and current
                and extract_season(current, self.season_mode) is None
                and re.search(r"[篇編章]$", current)):
            current = f"第{season_hint}季 {current}"

        part = extract_part(directory.name)
        if part is not None:
            # 篇章目录（第N部分）是硬条件，关键词必须同时写入「季 + 篇章」：
            # 只写其一会让不同季同篇章完全同分转人工（见 matcher.extract_part）。
            segs = [f"第{season_hint}季"] if season_hint else []
            segs.append(f"第{part}部分")
            current = " ".join(segs)
        elif season_hint is not None and season_hint >= 2 and not current and parent:
            current = f"第{season_hint}季"

        # 作品名提示（title_hint）：叶子名不含中文或为空、且与 current/parent
        # 不同时才用，否则同系列剧场版的罗马音目录名会全是更差的候选。
        if (title_hint and not _CJK_RE.search(current)
                and title_hint not in (current, parent)):
            keywords.append(title_hint)

        if parent and current and current not in parent:
            keywords.append(f"{parent} {current}")
            keywords.append(current)
            # 裸父级只作兜底候选、不进 keywords：它分化不了各季（Overlord/S1~S4
            # 会全匹配到第一季并按 bangumi_id 合并）；纯季数标记时连兜底都不给。
            if not self._is_season_only(current):
                fallbacks.append(parent)
        elif parent:
            # 叶子说不出信息 → 裸父级是唯一关键词，只能进具体候选。
            keywords.append(parent)
            if current and current not in parent:
                keywords.insert(0, f"{parent} {current}")
        elif current:
            keywords.append(current)

        # 去重保序，并剔除只剩季数的无效候选（搜索它会召来大量无关作品）。
        seen: set[str] = set()
        out: list[str] = []
        for k in keywords:
            k = re.sub(r"\s+", " ", k).strip()
            if not k or k in seen:
                continue
            if self._is_season_only(k):
                log.debug("丢弃无效候选关键词（仅季数）: %s", k)
                continue
            seen.add(k)
            out.append(k)
        if not out:
            # 具体候选全被剔干净 → 退回兜底候选；再没有就退回清洗后的目录名
            out = [k for k in (f.strip() for f in fallbacks) if k] \
                or [clean_title(directory.name)]
            return out, []
        return out, fallbacks

    def _is_season_only(self, text: str) -> bool:
        """判断关键词是否不含任何作品名信息（只剩季数标记或通用词）。

        通用词必须带数字才算有效（Season 3 / S1 / Part 2），
        否则「Season」会凭名称含 season 拿高分赢过正确条目。
        """
        stripped = _SEASON_ONLY_RE.sub(" ", text)
        stripped = re.sub(r"[\s\-_·・:：,，]+", "", stripped)
        if not stripped:
            return True
        return bool(_GENERIC_ONLY_RE.match(stripped))

    @staticmethod
    def _packed_season(raw_name: str) -> str:
        """取目录名里明确的季数标记并归一成「第X季」，取不到返回空串。"""
        season = extract_season(raw_name, "all")
        if season is None:
            return ""
        cn = "一二三四五六七八九十十一十二"
        return f"第{cn[season - 1]}季" if 1 <= season <= 12 else f"第{season}季"

    @staticmethod
    def _extract_from_packed(raw_name: str) -> str:
        """从打包层目录名提取可用的季数/篇章信息，提取不到返回空串。"""
        # 优先：识别明确的季数标记（S4 / 2nd Season / 第X季 / II）
        season_word = ScanWorker._packed_season(raw_name)
        if season_word:
            return season_word

        # 次选：从方括号块里挑一段「像作品副标题」的拉丁文
        blocks = re.findall(r"\[([^\]]+)\]", raw_name)
        for block in blocks:
            # 跳过纯数字/参数块（01-12、1080p、BDrip…）
            if re.fullmatch(r"[\d\-\s~.]+", block):
                continue
            if re.search(r"(?i)(1080p|720p|bdrip|webrip|hevc|x264|x265|gb|chs|cht|mp4|mkv|aac|flac)", block):
                continue
            # 跳过纯字幕组名（单个词且短）
            if len(block) < 6 or " " not in block.strip():
                continue
            cleaned = clean_title(block)
            if cleaned:
                return cleaned
        return ""

    # ========== 二、匹配与入库 ==========
    def _process(self, cand: ScanCandidate) -> None:
        """处理单个候选：匹配 Bangumi 并写入条目与集数。"""
        local_ep_count = len(cand.video_files)

        # 单条重扫没有上层目录可推系列名，cand.series_name 为空时会把库里的值
        # 抹掉（详情页「同系列」整行消失），所以先补回原值。
        if not cand.series_name:
            try:
                prev = self.db.find_subject_by_folder(str(cand.folder_path))
            except Exception:  # pragma: no cover - 查库失败不该中断扫描
                prev = None
            if prev is not None and (prev.series_name or "").strip():
                cand.series_name = prev.series_name.strip()

        # 不匹配 Bangumi：完全不联网。已有匹配只更新本地集数并保留元数据，
        # 新条目才按纯本地条目入库。
        if self.no_match:
            existing = None
            try:
                existing = self.db.find_subject_by_folder(str(cand.folder_path))
            except Exception:
                existing = None
            if existing is not None and existing.bangumi_id:
                self.created_subject_ids.append(int(existing.id))
                self.log_message.emit(
                    f"  ✓ 已加入（保留原有匹配）：{existing.name_cn or existing.name or cand.display_name}")
                self._fill_episodes(int(existing.id), None, cand)
                return
            # 新条目：按 folder_path 判重、bangumi_id 写 NULL、状态 manual（不弹待办）。
            subject_id = self.db.upsert_local_subject(
                folder_path=str(cand.folder_path),
                display_name=cand.display_name,
                series_name=cand.series_name,
                total_eps=len(cand.video_files),
            )
            self.created_subject_ids.append(subject_id)
            self.log_message.emit(f"  ✓ 已加入（未匹配）：{cand.display_name}")
            self._fill_episodes(subject_id, None, cand)
            return

        result = self.matcher.search_best(cand.keywords, local_ep_count)

        # 第二遍仅在具体候选全未命中时才用裸系列名兜底：它参与第一遍会
        # 压掉具体候选的正确结果（如续作被并进第一季）。
        if (result.subject is None and not result.network_failed
                and cand.fallback_keywords):
            fb = self.matcher.search_best(cand.fallback_keywords, local_ep_count)
            if fb.subject is not None:
                log.info("具体关键词未命中，改用系列名兜底 %s：%s",
                         cand.display_name, fb.reason)
                result = fb

        if result.subject is None:
            # 网络/接口失败与「确实没匹配项」要分开：前者可重试，后者需人工挑选。
            if result.network_failed:
                self._network_fail_streak += 1
                self.log_message.emit(
                    f"  ⚠ 联网匹配失败：{result.network_error or '网络不通'}")
            else:
                self._network_fail_streak = 0
                self.log_message.emit(f"  待手动确认：{result.reason}")
            created_pending = self._write_pending(cand, reason=result.reason)
            # 已有匹配被保留时不算待确认，否则汇总会出现"已匹配 + 待确认"的矛盾计数
            if created_pending:
                if result.network_failed:
                    self.match_failed.emit(
                        cand.display_name,
                        result.network_error or "网络不通")
                # 计数走信号而非日志文本：上面两条日志文案不同，文本匹配会漏。
                self.item_pending.emit(cand.display_name, result.reason)
            return

        self._network_fail_streak = 0
        subj = result.subject
        bangumi_id = subj["id"]

        # manual 且 bangumi_id 非空才保护（见 find_manual_subject_by_folder）；
        # 未匹配的纯本地条目继续正常匹配，成功后由 upsert_subject 就地升级。
        manual = self.db.find_manual_subject_by_folder(str(cand.folder_path))
        if manual is not None:
            self.log_message.emit(
                f"  跳过：该目录已有手动匹配（{manual.name_cn or manual.name}）"
            )
            # 回填必须用用户指定的 bangumi_id，不能用本次自动匹配结果（两者常不同）。
            self._fill_episodes(manual.id, manual.bangumi_id, cand)
            return

        name = subj.get("name", "")
        name_cn = subj.get("name_cn", "") or name
        cand.bangumi_name = name_cn
        cover_url = (subj.get("images") or {}).get("large", "")
        total_eps = subj.get("total_episodes") or subj.get("eps_count") or 0

        cover_path = ""
        if cover_url:
            try:
                cover_path = str(download_cover(
                    bangumi_id, cover_url, self.api.session, label=name_cn))
            except Exception as e:
                log.warning("封面下载失败 %s: %s", name_cn, e)

        subject_id = self.db.upsert_subject(
            bangumi_id=bangumi_id,
            name=name,
            name_cn=name_cn,
            cover_url=cover_url,
            cover_path=cover_path,
            total_eps=total_eps,
            folder_path=str(cand.folder_path),
            series_name=cand.series_name,
            # 顺路存 infobox 别名（零额外请求），供本地按别名搜索已入库条目。
            aliases=self.db.aliases_from_subject(subj),
            # 顺路存制作公司：优先取搜索响应的 infobox，缺了才补 /persons 请求；
            # 海报墙「制作公司」筛选栏依赖它。
            studio=self.api.studio_for(subj, bangumi_id),
            # 评分与首播日期直接来自搜索响应，供海报墙排序；缺值写空，排序排最后。
            score=extract_score(subj),
            air_date=extract_air_date(subj),
            # 站内排名：评分只有一位小数、同分多，它是「按评分」排序的主依据。
            rank=extract_rank(subj),
            match_state="auto",
        )
        # 顺路存前 10 个 tag（零额外请求）；失败不阻塞扫描。
        try:
            self.db.replace_subject_tags(subject_id, self.db.tags_from_subject(subj))
        except Exception as e:
            log.warning("写入条目标签失败 %s: %s", name_cn, e)
        self.log_message.emit(f"  ✓ {name_cn}（{result.score} 分：{result.reason}）")
        self.created_subject_ids.append(subject_id)
        self.item_matched.emit(subject_id, name_cn)
        self._fill_episodes(subject_id, bangumi_id, cand)

    def _write_pending(self, cand: ScanCandidate, reason: str) -> bool:
        """匹配失败时写入待确认条目；已有 Bangumi 匹配则保留原条目并返回 False。

        断网是临时状态，不降级已有匹配：保留名称与 bangumi_ep_id，只补入新文件。

        Returns:
            是否新建了待确认条目。
        """
        try:
            existing = self.db.find_subject_by_folder(str(cand.folder_path))
        except Exception as e:
            log.warning("查询已有条目失败 %s: %s", cand.folder_path, e)
            existing = None
        if existing is not None and existing.bangumi_id:
            log.info("匹配失败（%s），保留原有 Bangumi 匹配：%s",
                     reason, cand.folder_path)
            self.created_subject_ids.append(int(existing.id))
            self.match_kept.emit(
                existing.name_cn or existing.name or cand.display_name, reason)
            # 计入已匹配，避免汇总里既不算匹配也不算待确认。
            self.item_matched.emit(
                int(existing.id),
                existing.name_cn or existing.name or cand.display_name)
            self._fill_episodes(int(existing.id), int(existing.bangumi_id), cand)
            return False

        try:
            subject_id = self.db.upsert_pending_subject(
                folder_path=str(cand.folder_path),
                display_name=cand.display_name,
                series_name=cand.series_name,
            )
            log.info("待手动确认 %s：%s", cand.folder_path, reason)
            # 待确认条目也要记入 created_subject_ids，否则「添加动漫」会误报
            # 「没有找到可入库的视频」且不跳详情页。
            self.created_subject_ids.append(subject_id)
            self._fill_episodes(subject_id, None, cand)
        except Exception as e:
            log.warning("写入待确认条目失败 %s: %s", cand.folder_path, e)
            return False
        return True

    def _fill_episodes(
        self,
        subject_id: int,
        bangumi_id: Optional[int],
        cand: ScanCandidate,
    ) -> None:
        """写入该条目的集数记录。"""
        bgm_eps: list[dict] = []
        # 官方集数表是否成功取到（区别于「取到但为空表」）：只有失败时才
        # 沿用库里已有标题与 bangumi_ep_id。
        eps_fetch_ok = False
        if bangumi_id:
            # 优先用 Bangumi 正名（比本地目录名更准确），未匹配到则退回本地展示名
            bgm_log.bind_subject(bangumi_id, cand.bangumi_name or cand.display_name)
            try:
                bgm_eps = self.api.get_episodes(bangumi_id)
                eps_fetch_ok = True
            except BangumiError:
                pass
        # 官方集数表：键为官方序号（sort 优先、ep 兜底），用于标题回填与
        # _pick_ep_index 候选消歧；统一转 float 避免 int/str 静默查不到。
        ep_map: dict[float, dict] = {}
        for e in bgm_eps:
            try:
                key = float(e.get("sort") or e.get("ep"))
            except (TypeError, ValueError):
                continue
            ep_map.setdefault(key, e)

        # 已有集数记录（按文件路径索引）：取不到官方集数表时沿用它，
        # 否则一次失败重扫会把集标题换成文件名并抹掉 bangumi_ep_id。
        prev_by_path: dict[str, Episode] = {}
        if not eps_fetch_ok:
            try:
                prev_by_path = {
                    e.file_path: e for e in self.db.list_episodes(subject_id)
                    if e.file_path
                }
            except Exception as e:
                log.warning("读取已有集数失败 subject_id=%s: %s", subject_id, e)

        def _title_and_ep_id(bgm: dict, path: Path) -> tuple[Optional[int], str]:
            """返回本集应写入的 (bangumi_ep_id, 标题)：有官方数据用官方，否则沿用库里旧值，最后退回文件名。"""
            if not (bgm.get("id") or bgm.get("name_cn") or bgm.get("name")):
                prev = prev_by_path.get(str(path))
                if prev is not None and prev.title:
                    return prev.bangumi_ep_id, prev.title
            return bgm.get("id"), (bgm.get("name_cn")
                                   or bgm.get("name") or path.stem)

        # 四类文件：main 正片 / extras 已识别附加内容（序号排在正片后）/
        # extra 疑似附属兜底 / plain 无法识别集数（顺延在最后）。
        main_videos: list[tuple[float, Path]] = []
        extras_videos: list[tuple[str, Path]] = []      # (显示标签, 文件)
        extra_videos: list[tuple[str, Path]] = []
        plain_videos: list[tuple[str, Path]] = []
        number_matched = False    # 是否有文件按号命中了官方集数表
        for v in cand.video_files:
            # 附加内容整体关闭：直接跳过文件（不识别也不进兜底桶）；
            # 这些文件的历史播放记录会随收尾 prune 一并清理。
            if not self.extra_show:
                if extract_extra_index(v.name) is not None:
                    continue
                if is_extra_file(v.name):
                    continue
            # 附加内容必须在正片解析之前判定，否则 SP05 里的 05 会被当成第 5 集撞号。
            label = (extract_extra_index(v.name)
                     if self.extra_numbering else None)
            if label is not None:
                extras_videos.append((label, v))
                continue
            idx = _pick_ep_index(extract_ep_candidates(v.name), ep_map)
            if idx is not None:
                if idx in ep_map:
                    number_matched = True
                main_videos.append((idx, v))
            elif is_extra_file(v.name):
                extra_videos.append((v.stem, v))
            else:
                plain_videos.append((v.stem, v))

        # 单文件剧场版：只有 1 个 plain 且无正片/无法归类项时认作官方第 1 集
        # （附加内容不妨碍，extra 仍一票否决），并记为已按号命中以避免误报 ep_align。
        if (len(plain_videos) == 1 and not main_videos
                and not extra_videos and bgm_eps):
            official: list[dict] = []
            for e in bgm_eps:
                try:
                    if int(e.get("type") or 0) == 0:
                        official.append(e)
                except (TypeError, ValueError):
                    continue
            key: Optional[float] = None
            if len(official) == 1:
                try:
                    key = float(official[0].get("sort") or official[0].get("ep"))
                except (TypeError, ValueError):
                    key = None
            if key is not None:
                main_videos = [(key, plain_videos[0][1])]
                plain_videos = []
                # 记为已按号命中，否则 _align_by_order 会误打 ep_align 标记。
                number_matched = True

        main_videos.sort(key=lambda x: x[0])
        # 补号必须在排序之前，且按关键词分组从 1 找空位（避免 SP/OVA 互相占号）；
        # "已有编号"含尾部字母（Menu-A/B），字母前须有分隔符以免 Making 被误判。
        if extras_videos:
            used_by_kind: dict[str, set[int]] = {}
            for label, _ in extras_videos:
                m = re.search(r"(\d+|[\-_\s][A-Za-z])$", label)
                if m and m.group(1).isdigit():
                    used_by_kind.setdefault(label[:m.start()], set()).add(
                        int(m.group(1)))
            filled_extras: list[tuple[str, Path]] = []
            for label, v in extras_videos:
                if re.search(r"(\d+|[\-_\s][A-Za-z])$", label):
                    filled_extras.append((label, v))
                    continue
                used = used_by_kind.setdefault(label, set())
                n = 1
                while n in used:
                    n += 1
                used.add(n)
                filled_extras.append((f"{label}{n}", v))
            extras_videos = filled_extras

        # 排序按（关键词, 序号）分组，避免不同类型交错；字母尾巴折算位次参与排序。
        def _extras_sort_key(item: tuple[str, Path]) -> tuple[str, float]:
            """附加内容排序键：按（关键词, 序号/字母位次）。"""
            label, _ = item
            m = re.search(r"(\d+|[\-_\s][A-Za-z])$", label)
            if not m:
                return (label, 0.0)
            tail = m.group(1)
            if tail.isdigit():
                num = float(int(tail))
            else:
                num = float(ord(tail[-1].upper()) - ord("A") + 1)
            return (label[:m.start()], num)

        extras_videos.sort(key=_extras_sort_key)
        # 官方序号与本地全不匹配但数量一致 → 按顺序配对并改用官方序号
        # （见 _align_by_order）；受 ep_align_order 开关控制，关闭时一并清掉 ep_align 标记。
        if self.align_by_order:
            main_videos, aligned_by_order = _align_by_order(
                main_videos, ep_map, number_matched)
        else:
            aligned_by_order = False
        extra_videos.sort(key=lambda x: x[0])
        plain_videos.sort(key=lambda x: x[0])

        # 附属/未知内容统一从 max+0.5 起顺延（保持 0.5 间隔，便于「第 6.5 集」式展示）
        max_idx = max((i for i, _ in main_videos), default=0)
        next_extra_idx = max_idx + 0.5

        # 记录本次写入的 episode id 供收尾清理陈旧行；用实例属性避免四个循环都传参。
        self._written_episode_ids: set[int] = set()

        for idx, v in main_videos:
            bgm = ep_map.get(idx) or {}
            ep_id, title = _title_and_ep_id(bgm, v)
            self._written_episode_ids.add(self.db.upsert_episode(
                subject_id=subject_id,
                bangumi_ep_id=ep_id,
                ep_index=idx,
                # **必须显式清空 ep_label**。正片传空串覆盖。
                ep_label="",
                title=title,
                file_path=str(v),
            ))

        # 附加内容：ep_label 存显示标签（保留前导零）、排序值排正片后、标题优先取
        # 接口数据（当前 /v0/episodes 不返回 SP，实际走文件名）。
        extra_title_map: dict[float, dict] = {}
        for e in bgm_eps:
            try:
                if int(e.get("type") or 0) == 0:
                    continue
                extra_title_map[float(e.get("sort") or e.get("ep"))] = e
            except (TypeError, ValueError):
                continue

        # 排序值用标签序号；不同类序号会重复（SP1/OVA1），用 enumerate 位置做偏置保证唯一。
        for pos, (label, v) in enumerate(extras_videos, start=1):
            m = re.search(r"(\d+)\s*$", label)
            seq = int(m.group(1)) if m else pos
            bgm = extra_title_map.get(float(seq)) or {}
            ep_id, title = _title_and_ep_id(bgm, v)
            self._written_episode_ids.add(self.db.upsert_episode(
                subject_id=subject_id,
                bangumi_ep_id=ep_id,
                ep_index=extra_sort_index(label, pos, max_idx),
                ep_label=label,
                title=title,
                file_path=str(v),
            ))

        # 预告/菜单/NCOP 等：排在正片之后，不占用正片编号
        for _stem, v in extra_videos:
            ep_id, title = _title_and_ep_id({}, v)
            self._written_episode_ids.add(self.db.upsert_episode(
                subject_id=subject_id,
                bangumi_ep_id=ep_id,
                ep_index=next_extra_idx,
                ep_label="",          # 显式清空旧标签（理由见正片分支）
                title=title,
                file_path=str(v),
            ))
            next_extra_idx += 0.5

        # 兜底：其余识别不出含义的视频，继续顺延（避免互相覆盖 file_path）
        for _stem, v in plain_videos:
            ep_id, title = _title_and_ep_id({}, v)
            self._written_episode_ids.add(self.db.upsert_episode(
                subject_id=subject_id,
                bangumi_ep_id=ep_id,
                ep_index=next_extra_idx,
                ep_label="",          # 显式清空旧标签（理由见正片分支）
                title=title,
                file_path=str(v),
            ))
            next_extra_idx += 0.5

        # ---- 清理陈旧记录（重扫时必须做）----
        try:
            alive_ids = self._written_episode_ids
            if alive_ids:
                removed = self.db.prune_episodes(subject_id, alive_ids)
                if removed:
                    log.info("清理陈旧集数记录 subject_id=%s：%s 条",
                             subject_id, removed)
        except Exception as e:  # pragma: no cover - 清理失败不影响集数写入
            log.warning("清理陈旧集数记录失败 subject_id=%s: %s", subject_id, e)

        # 记录「集数按顺序对应」标记（详情页提示可能不准确）；每次填充都重写，
        # 下次按号对上会自动清除。
        try:
            self.db.set_subject_ep_align(subject_id, aligned_by_order)
        except Exception as e:  # pragma: no cover - 标记失败不影响集数写入
            log.warning("写入集数对应方式标记失败 subject_id=%s: %s",
                        subject_id, e)
