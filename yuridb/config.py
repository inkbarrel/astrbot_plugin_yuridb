"""配置读取与 YuriDB 标签/媒介/地区同义词归一。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def cfg_get(config: Mapping[str, Any] | None, path: str, default: Any = None) -> Any:
    """按点号路径读取嵌套配置（例如 'db.path'），兼容扁平字典。"""
    if not config:
        return default
    if path in config:
        return config[path]
    cur: Any = config
    for part in path.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def clamp_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, num))


# 基于 Akarin-qwq/YuriDB config/tag_aliases.json + 群聊常用黑话补充
TAG_ALIAS_GROUPS: list[tuple[str, list[str]]] = [
    ("百合", ["Yuri", "GL", "Girl x Girl Romance Only", "Girl x Girl Romance", "百合题材（GL）", "橘子"]),
    ("恋爱", ["Romance", "纯爱", "纯爱题材"]),
    ("日常", ["Slice of Life", "日常系/萌系风格（空气系）", "日常系", "空气系"]),
    ("校园", ["School", "High School", "All-girls School", "Boarding School", "校园背景", "女校"]),
    ("School Club", ["社团"]),
    ("奇幻", ["Fantasy", "奇幻题材", "Contemporary Fantasy", "Dark Fantasy", "Urban Fantasy"]),
    ("科幻", ["Science Fiction", "Sci-Fi", "科幻题材"]),
    ("悬疑", ["Mystery", "悬疑题材", "Detective Work", "推理", "解谜"]),
    ("搞笑", ["Comedy", "搞笑系风格（日常爆笑）", "喜剧"]),
    ("治愈", ["治愈系", "Iyashikei", "甜饼", "轻松"]),
    ("致郁", ["胃痛", "刀", "刀子", "虐"]),
    ("Drama", ["剧情"]),
    ("Psychological", ["Psychological Horror", "心理", "心理恐怖"]),
    ("战斗", ["Action", "Super Power", "动作"]),
    ("魔法", ["Magic"]),
    ("魔法少女", ["Mahou Shoujo"]),
    ("偶像（音乐）题材", ["Idol", "偶像"]),
    ("乐队", ["Band"]),
    ("音乐", ["Music"]),
    ("运动", ["Sports", "体育"]),
    ("美食", ["Food", "Food Discussions"]),
    ("历史", ["Historical"]),
    ("军事", ["Military"]),
    ("异世界", ["异世界背景", "Isekai"]),
    ("性行为描写", ["Sexual Content", "卖肉", "肉", "肉番", "R18"]),
    ("里番", ["Hentai"]),
    ("拔作", []),
    ("触手", ["Tentacles"]),
    ("扶她", ["Futanari", "futa"]),
    ("性转", ["性转换", "Gender Bending", "Crossdressing", "TS"]),
    ("伪娘", ["女装"]),
    ("猎奇", ["Gore", "Descriptions of Violence", "血腥"]),
    ("后宫", ["Female Harem", "Harem"]),
    ("乱交", ["Group Sex"]),
    ("女主人公", ["Female Protagonist", "女主"]),
    ("女女接吻", ["Kissing Scene", "接吻"]),
    ("女女性行为", ["Lesbian Sex", "Lesbian Sex Only"]),
    ("Lesbian Protagonist", ["Lesbian Heroine"]),
    ("轻百合", ["Cute Girls Doing Cute Things", "CGDCT"]),
    ("同性恋主题", ["LGBTQ+ Themes", "LGBTQ Issues", "LGBT"]),
    ("NTR", ["Netorare", "牛头人"]),
    ("Bloody Scenes", []),
    ("Horror", ["恐怖", "惊悚"]),
    ("四格", ["4-koma"]),
    ("Long Strip", ["条漫"]),
    ("短篇", ["短片", "短篇集", "Anthology"]),
    ("TV", ["TV 动画"]),
    ("剧场版", ["剧场动画", "电影"]),
    ("原创", ["二创", "同人"]),
    ("漫画改", ["漫改"]),
    ("轻小说改", ["小说改", "轻改"]),
    ("游戏改", ["GAL改"]),
    ("Galgame", ["GAL"]),
    ("都市背景", ["都市题材", "Urban"]),
    ("同居题材", ["Cohabitation", "同居"]),
    ("青春", ["Coming of Age"]),
    ("恋爱冒险游戏", ["文字冒险游戏（TAVG）", "视觉小说（VNG）"]),
    ("RPG", ["角色扮演游戏（RPG）"]),
    ("AVG", ["ADV"]),
    ("Kemonomimi", ["兽耳"]),
    ("女仆", ["Maids", "Maid Heroine"]),
    ("吸血鬼", ["Vampire", "Vampire Heroine"]),
    ("Time Loop", ["时间循环", "轮回"]),
    # 结局常用别名（VNDB ending_tags）
    ("Bad Ending(s)", ["BE", "Bad Ending", "坏结局", "悲剧结局"]),
    ("Only Good Endings", ["HE", "Good Ending", "好结局", "纯甜结局", "无BE"]),
    ("Multiple Endings", ["多结局"]),
    ("True Ending", ["TE", "真结局"]),
]

# 宽泛查询/排雷同义词组：当用户输入组内词（如 BE）时，同时匹配全部相关变体标签
TAG_MULTI_EXPANSIONS: dict[str, list[str]] = {
    "be": [
        "Bad Ending(s)",
        "Bad Endings with Story",
        "Only One Bad Ending",
        "Bad Endings with CG",
        "Bad Endings with H",
        "Bad Ending",
        "Tragic Ending",
        "BE",
    ],
    "坏结局": [
        "Bad Ending(s)",
        "Bad Endings with Story",
        "Only One Bad Ending",
        "Bad Endings with CG",
        "Bad Endings with H",
        "Bad Ending",
        "Tragic Ending",
    ],
    "悲剧结局": [
        "Bad Ending(s)",
        "Bad Endings with Story",
        "Only One Bad Ending",
        "Tragic Ending",
    ],
    "bad ending": [
        "Bad Ending(s)",
        "Bad Endings with Story",
        "Only One Bad Ending",
        "Bad Endings with CG",
        "Bad Endings with H",
        "Bad Ending",
    ],
    "he": [
        "Only Good Endings",
        "Only One Good Ending",
        "Good Ending",
        "HE",
    ],
}

_TAG_LOWER_TO_CANONICAL: dict[str, str] = {}
for _canonical, _variants in TAG_ALIAS_GROUPS:
    _TAG_LOWER_TO_CANONICAL[_canonical.lower()] = _canonical
    for _v in _variants:
        _TAG_LOWER_TO_CANONICAL[_v.lower()] = _canonical


def resolve_tag_candidates(raw_tag: str) -> list[str]:
    """把输入标签（含中英文别名/群聊常用黑话）解析为待匹配的候选词列表（规范词优先）。"""
    cleaned = (raw_tag or "").strip()
    if not cleaned:
        return []
    low = cleaned.lower()
    out: list[str] = []
    if low in TAG_MULTI_EXPANSIONS:
        out.extend(TAG_MULTI_EXPANSIONS[low])
    canonical = _TAG_LOWER_TO_CANONICAL.get(low)
    if canonical and canonical not in out:
        out.append(canonical)
    if cleaned not in out:
        out.append(cleaned)
    return out


MEDIA_TYPE_ALIASES: dict[str, str] = {
    "anime": "anime",
    "动画": "anime",
    "番": "anime",
    "番剧": "anime",
    "动漫": "anime",
    "manga": "manga",
    "漫画": "manga",
    "漫": "manga",
    "vn": "vn",
    "视觉小说": "vn",
    "gal": "vn",
    "galgame": "vn",
    "文字冒险": "vn",
    "橘游": "vn",
    "light_novel": "light_novel",
    "轻小说": "light_novel",
    "小说": "light_novel",
    "轻小": "light_novel",
    "ln": "light_novel",
    "novel": "light_novel",
    "game": "game",
    "游戏": "game",
    "other": "other",
    "其他": "other",
    "画集": "other",
    "同人志": "other",
}

MEDIA_TYPE_LABELS: dict[str, str] = {
    "anime": "动画",
    "manga": "漫画",
    "vn": "视觉小说/Galgame",
    "light_novel": "轻小说",
    "game": "游戏",
    "other": "其他",
}


def normalize_media_type(raw: str | None) -> str | None:
    if not raw:
        return None
    key = raw.strip().lower()
    if not key:
        return None
    return MEDIA_TYPE_ALIASES.get(key)


REGION_ALIASES: dict[str, str] = {
    "cn": "CN",
    "china": "CN",
    "国产": "CN",
    "中国": "CN",
    "中": "CN",
    "国gal": "CN",
    "jp": "JP",
    "japan": "JP",
    "日本": "JP",
    "日": "JP",
}


def normalize_region(raw: str | None) -> str | None:
    if not raw:
        return None
    key = raw.strip().lower()
    if not key:
        return None
    return REGION_ALIASES.get(key, raw.strip())


def normalize_confidence_list(raw: list[str] | str | None) -> list[str]:
    """规范化 yuri_confidence 列表，默认 ['high', 'medium']。"""
    valid = {"high", "medium", "low"}
    if raw is None:
        return ["high", "medium"]
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        s = str(item or "").strip().lower()
        if s in {"高", "纯百", "高纯度"}:
            s = "high"
        elif s in {"中", "中等"}:
            s = "medium"
        elif s in {"低", "轻"}:
            s = "low"
        elif s in {"all", "全部"}:
            return ["high", "medium", "low"]
        if s in valid and s not in out:
            out.append(s)
    return out or ["high", "medium"]
