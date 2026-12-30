"""LLM Function Calling 工具规格定义与参数容错执行层（纯 Python，不依赖 AstrBot）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from yuridb.config import cfg_get, clamp_int
from yuridb.db import DatabaseNotReadyError, YuriDBManager
from yuridb.fuzzy import FuzzyVectorIndex, fuzzy_find_works
from yuridb.query import (
    get_work_detail,
    list_tags,
    recommend_similar,
    search_characters,
    search_works,
)
from yuridb.store import YuriStateStore
from yuridb.yuripond import (
    YuriPondManager,
    YuriPondNotReadyError,
    filter_yuripond_games,
    find_yuripond_for_titles,
    search_yuripond_characters,
)


def _coerce_str_list(val: Any) -> list[str] | None:
    """容错转换：部分模型可能把数组参数传成逗号/顿号分隔字符串，统一转为 list[str]。"""
    if val is None:
        return None
    if isinstance(val, list):
        out = [str(x).strip() for x in val if str(x or "").strip()]
        return out or None
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            return None
        if cleaned.startswith("["):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x or "").strip()] or None
            except json.JSONDecodeError:
                pass
        for sep in ("、", "，", ","):
            if sep in cleaned:
                return [p.strip() for p in cleaned.split(sep) if p.strip()] or None
        return [cleaned]
    return [str(val).strip()]


def _coerce_opt_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _coerce_opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _coerce_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"1", "true", "yes", "y", "on"}:
            return True
        if low in {"0", "false", "no", "n", "off"}:
            return False
    return bool(val)


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "yuri_search_works",
        "description": (
            "在 YuriDB 百合作品库中检索或按多维条件筛选作品（支持动画/漫画/视觉小说/轻小说/游戏）。"
            "支持严格排雷（exclude_tags，跨源实体级排除，如 Bad Ending(s)/致郁/猎奇/扶她/性转/NTR）"
            "与 10 分制评分过滤，返回按实体去重后的紧凑摘要列表。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "可选：中/日/英作品标题或关键词。",
                },
                "media_type": {
                    "type": "string",
                    "enum": ["anime", "manga", "vn", "light_novel", "game", "other"],
                    "description": (
                        "可选：媒介类型（anime 动画 / manga 漫画 / vn 视觉小说或Galgame / "
                        "light_novel 轻小说 / game 其他游戏）。"
                    ),
                },
                "region": {
                    "type": "string",
                    "description": "可选：地区，如国产作品传 'CN'。",
                },
                "yuri_confidence": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["high", "medium", "low"]},
                    "description": "可选：百合纯度置信度，默认 ['high','medium']；要求纯百/高纯度时传 ['high']。",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：必须包含的标签列表（支持常见中文/英文别名，如 ['校园','治愈']）。",
                },
                "exclude_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选：严格排除的雷点标签列表"
                        "（如 ['Bad Ending(s)','致郁','猎奇','扶她','性转','后宫','NTR']）。"
                    ),
                },
                "match_all_tags": {
                    "type": "boolean",
                    "description": "可选：多 tags 时是否要求全部命中，默认 true；查出 0 条时可放宽为 false。",
                },
                "year_min": {
                    "type": "integer",
                    "description": "可选：最早年份（含），如 2020。",
                },
                "year_max": {
                    "type": "integer",
                    "description": "可选：最晚年份（含）。",
                },
                "min_score": {
                    "type": "number",
                    "description": "可选：最低评分（10 分制，如 8.0；传百分制如 80 也会自动折算）。",
                },
                "sort_by": {
                    "type": "string",
                    "enum": ["relevance", "score", "popularity", "year"],
                    "description": "可选：排序方式，默认 relevance。",
                },
                "limit": {
                    "type": "integer",
                    "description": "可选：返回条数（1~20，默认 8）。",
                },
            },
            "required": [],
        },
    },
    {
        "name": "yuri_get_work_detail",
        "description": (
            "查询某部百合作品的详细档案（跨源聚合信息、别名、评分、标签、结局预警、简介、角色与长剧情）。"
            "直接支持传中/日/英作品名、entity_id 或 work_id。默认不返回剧透细节。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id_or_title": {
                    "type": "string",
                    "description": "作品名（中/日/英文均可）、entity_id 或单源 work_id。",
                },
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["meta", "summary", "tags", "characters", "enrichments", "all_sources"],
                    },
                    "description": (
                        "可选：按需展开区块，默认 ['meta','summary','tags']。"
                        "查角色加 'characters'；仅在用户明确要求详细剧情/剧透时加 'enrichments'。"
                    ),
                },
                "include_spoiler": {
                    "type": "boolean",
                    "description": "可选：是否展开角色详细简介等可能含剧透的内容，默认 false。",
                },
            },
            "required": ["id_or_title"],
        },
    },
    {
        "name": "yuri_recommend_similar",
        "description": "基于规范化标签与剧情标签权重，推荐与某部百合作品风格相似的其他作品（支持排雷）。",
        "parameters": {
            "type": "object",
            "properties": {
                "id_or_title": {
                    "type": "string",
                    "description": "参考作品名、entity_id 或 work_id。",
                },
                "same_media_only": {
                    "type": "boolean",
                    "description": "可选：是否只推荐相同媒介类型，默认 false。",
                },
                "exclude_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：需排雷排除的标签列表。",
                },
                "limit": {
                    "type": "integer",
                    "description": "可选：推荐条数（1~20，默认 6）。",
                },
            },
            "required": ["id_or_title"],
        },
    },
    {
        "name": "yuri_search_characters",
        "description": (
            "在 YuriDB 中检索百合作品角色档案，支持按角色名、声优（CV）、角色定位、"
            "关系明确度/双向性或生日（MM-DD）反查出处。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "可选：角色中文名/日文原名/声优名关键词。",
                },
                "cv": {
                    "type": "string",
                    "description": "可选：按配音演员（CV）名模糊匹配。",
                },
                "role": {
                    "type": "string",
                    "description": "可选：角色定位（如 主角 / 配角 / MAIN / main）。",
                },
                "explicitness": {
                    "type": "string",
                    "description": "可选：关系明确度（如 明确交往 / 潜在恋爱 / 非恋爱）。",
                },
                "mutuality": {
                    "type": "string",
                    "description": "可选：相互性（如 双向 / 单向）。",
                },
                "birthday": {
                    "type": "string",
                    "description": "可选：角色生日，格式 MM-DD（如 02-19）。",
                },
                "limit": {
                    "type": "integer",
                    "description": "可选：返回条数（1~30，默认 10）。",
                },
            },
            "required": [],
        },
    },
    {
        "name": "yuri_fuzzy_find",
        "description": (
            "根据用户的模糊剧情片段、人物外貌/关系记忆或氛围描述反查作品名（混合语义向量 + 关键词 RRF 召回）。"
            "仅当用户忘记作品名、只记得零碎情节或人设线索时调用；已知作品名请直接用 yuri_get_work_detail。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "提炼后的模糊剧情/人设/名场面描述句（去掉口语废话，保留关键设定与情节）。",
                },
                "media_type": {
                    "type": "string",
                    "enum": ["anime", "manga", "vn", "light_novel", "game", "other"],
                    "description": "可选：用户提到的媒介类型（动画/漫画/视觉小说等）。",
                },
                "region": {
                    "type": "string",
                    "description": "可选：地区线索，如国产传 'CN'。",
                },
                "exclude_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：需排雷排除的标签。",
                },
                "year_min": {
                    "type": "integer",
                    "description": "可选：大致最早年份。",
                },
                "year_max": {
                    "type": "integer",
                    "description": "可选：大致最晚年份。",
                },
                "limit": {
                    "type": "integer",
                    "description": "可选：返回候选条数（1~15，默认 8）。",
                },
            },
            "required": ["description"],
        },
    },
    {
        "name": "yuri_filter_yuripond",
        "description": (
            "在 YuriPond（百合池）人工精标 29 维度百合游戏/VN 库中精确筛选或严格排雷。"
            "支持按女性含量（全女/主要角色全女）、百合性质（爱情/情感羁绊/友情）、官中、国产/海外、"
            "Steam好评等级、免费、配音语言/密度、玩法/元素标签筛选，并支持严格排除争议设定"
            "（扶她/跨性别/有毒关系/ABO）、AI绘画/AI配音及敏感关系（NTR/后宫/三角/骨科等）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "可选：游戏名、制作组、角色或 CV 关键词。",
                },
                "yuri_nature": {
                    "type": "string",
                    "enum": ["爱情", "情感羁绊", "友情类互动"],
                    "description": "可选：百合性质（真百选 '爱情'，轻百选 '情感羁绊'）。",
                },
                "female_ratio": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["全女", "主要角色全女", "非全女"]},
                    "description": "可选：女性含量，如只要全女传 ['全女']，接受无男主传 ['全女','主要角色全女']。",
                },
                "has_chinese": {
                    "type": "boolean",
                    "description": "可选：是否要求有官方中文（true=有官中，false=无官中）。",
                },
                "region": {
                    "type": "string",
                    "enum": ["国产", "海外"],
                    "description": "可选：属地分类（国产 / 海外）。",
                },
                "category": {
                    "type": "string",
                    "description": "可选：游戏类别（如 视觉小说 / 角色扮演 / AVG / 互动小说 / 动作 / 类肉鸽）。",
                },
                "platform": {
                    "type": "string",
                    "description": "可选：发售平台（如 Steam / Switch / itch / DLsite）。",
                },
                "release_status": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["已发售", "完成Demo", "完成商品页", "初步宣传"]},
                    "description": (
                        "可选：发售阶段列表（传单值或数组均可）。"
                        "只要能立刻玩的传 ['已发售']；查即将发售/Demo 传 ['完成Demo','完成商品页']。"
                    ),
                },
                "rating": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：评价等级（如 ['好评如潮','特别好评'] 或 '好评以上'）。",
                },
                "free_only": {
                    "type": "boolean",
                    "description": "可选：是否仅筛选免费游戏，默认 false。",
                },
                "voice_lang": {
                    "type": "string",
                    "description": "可选：配音语言（普通话配音/中配、日文配音/日配、英语配音）。",
                },
                "voice_density": {
                    "type": "string",
                    "description": "可选：配音密度（全配音、主要角色配音、无配音）。",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：包含的元素/关系/玩法标签（如 ['悬疑','校园'] 或 ['幼驯染']）。",
                },
                "exclude_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选：严格排除的雷点标签"
                        "（如 ['NTR','后宫','三角关系','扶她','AI绘画','AI配音','心理恐怖','骨科']）。"
                    ),
                },
                "exclude_controversial": {
                    "type": "boolean",
                    "description": "可选：一键排除所有标注争议设定（扶她/跨性别/有毒关系/ABO）的游戏。",
                },
                "exclude_ai": {
                    "type": "boolean",
                    "description": "可选：一键排除使用 AI 绘画或 AI 配音的游戏。",
                },
                "match_all_tags": {
                    "type": "boolean",
                    "description": "可选：多 tags 时是否全部命中，默认 true。",
                },
                "year_min": {
                    "type": "integer",
                    "description": "可选：最早发售年份（含）。",
                },
                "year_max": {
                    "type": "integer",
                    "description": "可选：最晚发售年份（含）。",
                },
                "sort_by": {
                    "type": "string",
                    "enum": ["rating", "year", "updated", "relevance"],
                    "description": "可选：排序方式，默认 rating（按好评等级优先）。",
                },
                "limit": {
                    "type": "integer",
                    "description": "可选：返回条数（1~20，默认 8）。",
                },
            },
            "required": [],
        },
    },
    {
        "name": "yuri_list_tags",
        "description": (
            "按频次列出 YuriDB 库内合法的规范化标签词表（general/ending/plot），"
            "用于在不确定标签写法前核对。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": ["general", "ending", "plot"],
                    "description": "可选：标签分类（general 常规 / ending 结局 / plot 剧情）。",
                },
                "prefix": {
                    "type": "string",
                    "description": "可选：标签前缀过滤。",
                },
                "limit": {
                    "type": "integer",
                    "description": "可选：返回条数（1~200，默认 40）。",
                },
            },
            "required": [],
        },
    },
]


class YuriToolDispatcher:
    """将 LLM 工具调用路由到 YuriDB / YuriPond / FuzzyVectorIndex，并在独立线程执行只读查询。"""

    def __init__(
        self,
        db: YuriDBManager,
        config_getter: Callable[[str, Any], Any] | None = None,
        *,
        store: YuriStateStore | None = None,
        vector_index: FuzzyVectorIndex | None = None,
        embed_fn: Callable[[str], Awaitable[list[float] | None]] | None = None,
        yuripond: YuriPondManager | None = None,
    ) -> None:
        self._db = db
        self._cfg = config_getter or (lambda key, default=None: default)
        self._store = store
        self._vector_index = vector_index
        self._embed_fn = embed_fn
        self._yuripond = yuripond

    async def execute(self, tool_name: str, **kwargs: Any) -> str:
        try:
            query_vector: list[float] | None = None
            if tool_name == "yuri_fuzzy_find":
                desc = str(kwargs.get("description") or "").strip()
                if desc and self._embed_fn is not None and self._vector_index and self._vector_index.is_ready:
                    try:
                        query_vector = await self._embed_fn(desc)
                    except Exception:
                        query_vector = None
            result = await asyncio.to_thread(self._execute_sync, tool_name, kwargs, query_vector)
            return _dump_json(result)
        except (DatabaseNotReadyError, YuriPondNotReadyError) as exc:
            return _dump_json({"error": str(exc)})
        except Exception as exc:
            return _dump_json({"error": f"YuriDB 查询异常：{exc}"})

    def enrich_detail_with_yuripond(self, detail: dict[str, Any], raw_query: str) -> dict[str, Any]:
        """将 YuriPond 人工精标排雷卡片自动融合进作品详情；若主库未命中则回退查 YuriPond。"""
        if self._yuripond is None or not self._yuripond.is_ready:
            return detail
        status = detail.get("status")
        if status == "ok":
            meta = detail.get("meta") or {}
            titles = [
                meta.get("primary_title"),
                meta.get("title_zh"),
                meta.get("title_orig"),
                meta.get("title_en"),
                raw_query,
            ]
            try:
                yp_card = self._yuripond.run_read(lambda c: find_yuripond_for_titles(c, titles))
            except Exception:
                yp_card = None
            if yp_card:
                detail["yuripond_profile"] = yp_card
                warns = list(detail.get("spoiler_warnings") or [])
                for w in yp_card.get("warnings") or []:
                    if w not in warns:
                        warns.append(w)
                detail["spoiler_warnings"] = warns
            return detail

        if status == "not_found" and raw_query.strip():
            resolved_title = (
                self._store.resolve_title_alias(raw_query.strip())
                if self._store is not None
                else raw_query.strip()
            )
            try:
                yp_card = self._yuripond.run_read(
                    lambda c: find_yuripond_for_titles(c, [resolved_title, raw_query])
                )
                if yp_card is None:
                    yp_search = self._yuripond.run_read(
                        lambda c: filter_yuripond_games(
                            c, query=resolved_title, sort_by="relevance", limit=3, store=self._store
                        )
                    )
                    items = yp_search.get("items") or []
                    if len(items) == 1:
                        yp_card = items[0]
            except Exception:
                yp_card = None
            if yp_card:
                return {
                    "status": "ok",
                    "resolved": {
                        "input": raw_query,
                        "entity_id": None,
                        "primary_id": f"yuripond:{yp_card['yuripond_id']}",
                        "members": [{"id": f"yuripond:{yp_card['yuripond_id']}", "source": "yuripond"}],
                    },
                    "meta": {
                        "primary_title": yp_card["title"],
                        "title_zh": yp_card["title"],
                        "media_type": "vn",
                        "region": "CN" if yp_card.get("region") == "国产" else None,
                        "year": yp_card.get("year"),
                        "score": None,
                        "yuri_confidence": "high" if yp_card.get("yuri_nature") == "爱情" else "medium",
                        "sources": ["yuripond"],
                        "urls": [yp_card["url"]],
                    },
                    "summary": yp_card.get("plot"),
                    "tags": {
                        "general": list(yp_card.get("elements") or []),
                        "ending": list(yp_card.get("ending_structure") or []),
                        "plot": list(yp_card.get("relationships") or []),
                    },
                    "spoiler_warnings": list(yp_card.get("warnings") or []),
                    "yuripond_profile": yp_card,
                }
        return detail

    def merge_yuripond_characters(
        self,
        result: dict[str, Any],
        *,
        query: str | None = None,
        cv: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """在角色/CV 查询结果中合并 YuriPond 的中文角色与中/日 CV 记录。"""
        if self._yuripond is None or not self._yuripond.is_ready:
            return result
        if result.get("error") or (not query and not cv):
            return result
        try:
            yp_items = self._yuripond.run_read(
                lambda c: search_yuripond_characters(c, query=query, cv=cv, limit=limit)
            )
        except Exception:
            return result
        if not yp_items:
            return result
        existing = list(result.get("items") or [])
        seen = {(str(it.get("name") or "").lower(), str(it.get("work_title") or "").lower()) for it in existing}
        added = 0
        for it in yp_items:
            key = (str(it.get("name") or "").lower(), str(it.get("work_title") or "").lower())
            if key in seen:
                continue
            seen.add(key)
            existing.append(it)
            added += 1
        result["items"] = existing[:limit]
        result["total"] = int(result.get("total", 0)) + added
        return result

    def _execute_sync(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        query_vector: list[float] | None = None,
    ) -> dict[str, Any]:
        default_limit = clamp_int(self._cfg("query.default_limit", 8), 8, 1, 20)
        default_max_chars = clamp_int(self._cfg("query.default_detail_max_chars", 1500), 1500, 200, 6000)
        include_non_keep = _coerce_bool(self._cfg("query.include_non_keep", False), False)
        filter_extreme_nsfw = _coerce_bool(self._cfg("query.filter_extreme_nsfw", True), True)

        if tool_name == "yuri_search_works":
            return self._db.run_read(
                lambda conn: search_works(
                    conn,
                    query=kwargs.get("query"),
                    media_type=kwargs.get("media_type"),
                    region=kwargs.get("region"),
                    yuri_confidence=_coerce_str_list(kwargs.get("yuri_confidence")),
                    tags=_coerce_str_list(kwargs.get("tags")),
                    exclude_tags=_coerce_str_list(kwargs.get("exclude_tags")),
                    match_all_tags=_coerce_bool(kwargs.get("match_all_tags"), True),
                    year_min=_coerce_opt_int(kwargs.get("year_min")),
                    year_max=_coerce_opt_int(kwargs.get("year_max")),
                    min_score=_coerce_opt_float(kwargs.get("min_score")),
                    sort_by=str(kwargs.get("sort_by") or "relevance"),
                    limit=_coerce_opt_int(kwargs.get("limit")) or default_limit,
                    include_non_keep=include_non_keep,
                    filter_extreme_nsfw=filter_extreme_nsfw,
                    store=self._store,
                )
            )

        if tool_name == "yuri_get_work_detail":
            target = str(kwargs.get("id_or_title") or kwargs.get("id") or "").strip()
            if not target:
                return {"error": "缺少必填参数 id_or_title"}
            detail = self._db.run_read(
                lambda conn: get_work_detail(
                    conn,
                    target,
                    sections=_coerce_str_list(kwargs.get("sections")),
                    max_chars=default_max_chars,
                    include_spoiler=_coerce_bool(kwargs.get("include_spoiler"), False),
                    store=self._store,
                )
            )
            return self.enrich_detail_with_yuripond(detail, target)

        if tool_name == "yuri_filter_yuripond":
            if self._yuripond is None or not self._yuripond.is_ready:
                return {"error": "YuriPond 百合池排雷库尚未同步，请在 WebUI 或通过 /yuri 同步百合池 拉取"}
            has_cn_raw = kwargs.get("has_chinese")
            has_cn: bool | str | None = None
            if has_cn_raw is not None and has_cn_raw != "":
                if not isinstance(has_cn_raw, str) or has_cn_raw.lower() in {"true", "false", "1", "0"}:
                    has_cn = _coerce_bool(has_cn_raw, True)
                else:
                    has_cn = has_cn_raw
            return self._yuripond.run_read(
                lambda conn: filter_yuripond_games(
                    conn,
                    query=kwargs.get("query"),
                    yuri_nature=kwargs.get("yuri_nature"),
                    female_ratio=_coerce_str_list(kwargs.get("female_ratio")),
                    has_chinese=has_cn,
                    region=kwargs.get("region"),
                    category=kwargs.get("category"),
                    platform=kwargs.get("platform"),
                    release_status=_coerce_str_list(kwargs.get("release_status")),
                    rating=_coerce_str_list(kwargs.get("rating")),
                    free_only=_coerce_bool(kwargs.get("free_only"), False),
                    voice_lang=kwargs.get("voice_lang"),
                    voice_density=kwargs.get("voice_density"),
                    tags=_coerce_str_list(kwargs.get("tags")),
                    exclude_tags=_coerce_str_list(kwargs.get("exclude_tags")),
                    match_all_tags=_coerce_bool(kwargs.get("match_all_tags"), True),
                    exclude_controversial=_coerce_bool(kwargs.get("exclude_controversial"), False),
                    exclude_ai=_coerce_bool(kwargs.get("exclude_ai"), False),
                    year_min=_coerce_opt_int(kwargs.get("year_min")),
                    year_max=_coerce_opt_int(kwargs.get("year_max")),
                    sort_by=str(kwargs.get("sort_by") or "rating"),
                    limit=_coerce_opt_int(kwargs.get("limit")) or default_limit,
                    store=self._store,
                )
            )

        if tool_name == "yuri_recommend_similar":
            target = str(kwargs.get("id_or_title") or kwargs.get("id") or "").strip()
            if not target:
                return {"error": "缺少必填参数 id_or_title"}
            return self._db.run_read(
                lambda conn: recommend_similar(
                    conn,
                    target,
                    limit=_coerce_opt_int(kwargs.get("limit")) or 6,
                    same_media_only=_coerce_bool(kwargs.get("same_media_only"), False),
                    exclude_tags=_coerce_str_list(kwargs.get("exclude_tags")),
                    store=self._store,
                )
            )

        if tool_name == "yuri_fuzzy_find":
            desc = str(kwargs.get("description") or "").strip()
            if not desc:
                return {"error": "缺少必填参数 description"}
            return self._db.run_read(
                lambda conn: fuzzy_find_works(
                    conn,
                    description=desc,
                    vector_index=self._vector_index,
                    query_vector=query_vector,
                    media_type=kwargs.get("media_type"),
                    region=kwargs.get("region"),
                    exclude_tags=_coerce_str_list(kwargs.get("exclude_tags")),
                    year_min=_coerce_opt_int(kwargs.get("year_min")),
                    year_max=_coerce_opt_int(kwargs.get("year_max")),
                    limit=_coerce_opt_int(kwargs.get("limit")) or default_limit,
                )
            )

        if tool_name == "yuri_search_characters":
            lim = _coerce_opt_int(kwargs.get("limit")) or 10
            res = self._db.run_read(
                lambda conn: search_characters(
                    conn,
                    query=kwargs.get("query"),
                    cv=kwargs.get("cv"),
                    role=kwargs.get("role"),
                    explicitness=kwargs.get("explicitness"),
                    mutuality=kwargs.get("mutuality"),
                    birthday=kwargs.get("birthday"),
                    limit=lim,
                )
            )
            if not any(kwargs.get(k) for k in ("birthday", "explicitness", "mutuality", "role")):
                res = self.merge_yuripond_characters(
                    res, query=kwargs.get("query"), cv=kwargs.get("cv"), limit=lim
                )
            return res

        if tool_name == "yuri_list_tags":
            return self._db.run_read(
                lambda conn: list_tags(
                    conn,
                    category=kwargs.get("category"),
                    prefix=kwargs.get("prefix"),
                    limit=_coerce_opt_int(kwargs.get("limit")) or 40,
                )
            )

        return {"error": f"未知工具：{tool_name}"}


def make_tool_executor(dispatcher: YuriToolDispatcher, tool_name: str) -> Callable[..., Awaitable[str]]:
    async def _run(**kwargs: Any) -> str:
        return await dispatcher.execute(tool_name, **kwargs)

    return _run


def resolve_db_path(config: dict[str, Any] | None, default_data_dir: Path) -> Path:
    configured = str(cfg_get(config, "db.path", "") or "").strip()
    if configured:
        return Path(configured)
    return default_data_dir / "yuridb.sqlite"
