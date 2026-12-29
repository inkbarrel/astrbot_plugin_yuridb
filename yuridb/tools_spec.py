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
    """将 6 个 LLM 工具调用路由到 YuriDBManager / FuzzyVectorIndex，并在独立线程中执行只读查询。"""

    def __init__(
        self,
        db: YuriDBManager,
        config_getter: Callable[[str, Any], Any] | None = None,
        *,
        store: YuriStateStore | None = None,
        vector_index: FuzzyVectorIndex | None = None,
        embed_fn: Callable[[str], Awaitable[list[float] | None]] | None = None,
    ) -> None:
        self._db = db
        self._cfg = config_getter or (lambda key, default=None: default)
        self._store = store
        self._vector_index = vector_index
        self._embed_fn = embed_fn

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
        except DatabaseNotReadyError as exc:
            return _dump_json({"error": str(exc)})
        except Exception as exc:
            return _dump_json({"error": f"YuriDB 查询异常：{exc}"})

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
            return self._db.run_read(
                lambda conn: get_work_detail(
                    conn,
                    target,
                    sections=_coerce_str_list(kwargs.get("sections")),
                    max_chars=default_max_chars,
                    include_spoiler=_coerce_bool(kwargs.get("include_spoiler"), False),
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
            return self._db.run_read(
                lambda conn: search_characters(
                    conn,
                    query=kwargs.get("query"),
                    cv=kwargs.get("cv"),
                    role=kwargs.get("role"),
                    explicitness=kwargs.get("explicitness"),
                    mutuality=kwargs.get("mutuality"),
                    birthday=kwargs.get("birthday"),
                    limit=_coerce_opt_int(kwargs.get("limit")) or 10,
                )
            )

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
