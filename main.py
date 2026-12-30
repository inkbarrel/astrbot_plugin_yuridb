"""YuriDB 百合作品知识库 AstrBot 插件入口（v0.3.0）。"""

# 导入服务前必须刷新本插件的顶层包缓存，确保 AstrBot 热重载生效。
# ruff: noqa: E402

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

_service_dir = Path(__file__).resolve().parent / "yuridb"
for _module_name, _module in sorted(tuple(sys.modules.items()), reverse=True):
    if _module_name == "yuridb" or _module_name.startswith("yuridb."):
        _module_file = getattr(_module, "__file__", None)
        if not _module_file:
            continue
        try:
            _owned = Path(_module_file).resolve().is_relative_to(_service_dir)
        except (OSError, ValueError, RuntimeError):
            continue
        if _owned:
            sys.modules.pop(_module_name, None)

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from pydantic import Field
from pydantic.dataclasses import dataclass

try:
    from astrbot.core.star.filter.command import GreedyStr
except ImportError:  # pragma: no cover - 兼容旧版 AstrBot
    GreedyStr = str  # type: ignore[misc, assignment]

from yuridb.config import cfg_get, clamp_int
from yuridb.db import DatabaseNotReadyError, YuriDBManager
from yuridb.formatter import (
    format_character_list,
    format_db_stats,
    format_work_detail,
    format_work_list,
    format_yuripond_list,
    parse_find_command_args,
)
from yuridb.fuzzy import FuzzyVectorIndex, fuzzy_find_works
from yuridb.query import (
    get_db_stats,
    get_work_detail,
    recommend_similar,
    search_characters,
    search_works,
)
from yuridb.store import YuriStateStore
from yuridb.strategy import COMPACT_SEARCH_STRATEGY
from yuridb.tools_spec import (
    TOOL_SPECS,
    YuriToolDispatcher,
    make_tool_executor,
    resolve_db_path,
)
from yuridb.web_api import YuriWebService, register_web_routes
from yuridb.yuripond import (
    YuriPondManager,
    YuriPondNotReadyError,
    filter_yuripond_games,
    get_yuripond_stats,
    parse_yuripond_command_args,
    sync_yuripond_online,
)

_BIRTHDAY_RE = re.compile(r"^(?:\d{1,4}-)?\d{1,2}-\d{1,2}$")


def _extract_event_scope(event: Any) -> tuple[str | None, str | None, bool]:
    if event is None:
        return None, None, True
    gid = ""
    try:
        gid = str(event.get_group_id() or "").strip()
    except Exception:
        gid = ""
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip() or None
    is_private = not bool(gid)
    return (gid or None), umo, is_private


def _build_function_tool(
    spec: dict[str, Any],
    dispatcher: YuriToolDispatcher,
    access_checker: Any,
) -> FunctionTool:
    tool_name = str(spec["name"])
    tool_desc = str(spec["description"])
    tool_params = dict(spec["parameters"])
    executor = make_tool_executor(dispatcher, tool_name)

    @dataclass
    class _YuriFunctionTool(FunctionTool[AstrAgentContext]):
        name: str = tool_name
        description: str = tool_desc
        parameters: dict = Field(default_factory=lambda: tool_params)

        async def call(
            self,
            context: ContextWrapper[AstrAgentContext],
            **kwargs: Any,
        ) -> ToolExecResult:
            event = getattr(getattr(context, "context", None), "event", None)
            if event is not None and not access_checker(event, "llm"):
                return json.dumps(
                    {"error": "当前群聊未开启 YuriDB 百合知识库功能"},
                    ensure_ascii=False,
                )
            return await executor(**kwargs)

    _YuriFunctionTool.__name__ = f"Tool_{tool_name}"
    _YuriFunctionTool.__qualname__ = _YuriFunctionTool.__name__
    _YuriFunctionTool.__module__ = __name__
    return _YuriFunctionTool()


class AstrBotPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._registered_tool_names: list[str] = []

        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_yuridb"
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = resolve_db_path(config, data_dir)

        self.db = YuriDBManager(db_path)
        self.yuripond = YuriPondManager(data_dir / "yuripond.sqlite")
        self.store = YuriStateStore(data_dir)
        self.vector_index = FuzzyVectorIndex(data_dir)

        self.dispatcher = YuriToolDispatcher(
            self.db,
            config_getter=lambda key, default=None: cfg_get(self.config, key, default),
            store=self.store,
            vector_index=self.vector_index,
            embed_fn=self._embed_query,
            yuripond=self.yuripond,
        )

        if self.db.load():
            logger.info(f"yuridb: 已加载数据库 {self.db.db_path}")
        else:
            logger.warning(f"yuridb: 数据库暂未就绪 — {self.db.last_error}")

        if self.yuripond.load():
            yp_st = self.yuripond.run_read(
                lambda c: get_yuripond_stats(c, self.yuripond.db_path, self.yuripond.file_size_bytes)
            )
            logger.info(
                f"yuridb: 已加载 YuriPond 百合池 {yp_st['counts']['games']} 部精标游戏 "
                f"({yp_st['file_size_mb']} MB, source={yp_st['source']})"
            )
        else:
            logger.info("yuridb: 未检测到 yuripond.sqlite，可在 WebUI 或使用 /yuri 同步百合池 一键拉取")

        if self.vector_index.load():
            st = self.vector_index.status()
            logger.info(
                f"yuridb: 已加载模糊向量索引 {st['count']}×{st['dim']} ({st['file_size_mb']} MB)"
            )
        else:
            logger.info("yuridb: 未检测到模糊向量索引，模糊寻作将使用关键词降级模式")

        if bool(cfg_get(self.config, "strategy.enable_llm_tools", True)):
            self._register_llm_tools()

        self.web_service = YuriWebService(
            db=self.db,
            store=self.store,
            vector_index=self.vector_index,
            config=self.config,
            save_config_cb=self._save_plugin_config,
            embed_fn=self._embed_query,
            embedding_info_fn=self._get_embedding_info,
            yuripond=self.yuripond,
        )
        try:
            register_web_routes(self.context, self.web_service, logger)
        except Exception as exc:
            logger.warning(f"yuridb: 注册 WebUI 路由失败（不影响核心功能）：{exc}")

    def _save_plugin_config(self) -> None:
        if hasattr(self.config, "save_config"):
            self.config.save_config()

    def _is_event_allowed(self, event: Any, channel: str = "command") -> bool:
        gid, umo, is_private = _extract_event_scope(event)
        return self.store.is_session_allowed(
            group_id=gid,
            unified_msg_origin=umo,
            is_private=is_private,
            channel=channel,
        )

    def _pick_embedding_provider(self) -> Any:
        if not bool(cfg_get(self.config, "fuzzy.enable", True)):
            return None
        try:
            providers = self.context.get_all_embedding_providers() or []
        except Exception:
            return None
        if not providers:
            return None
        target_id = str(cfg_get(self.config, "fuzzy.embedding_provider_id", "") or "").strip()
        if target_id:
            for p in providers:
                meta = p.meta() if callable(getattr(p, "meta", None)) else None
                pid = getattr(meta, "id", None) or getattr(p, "id", None)
                if pid == target_id:
                    return p
        return providers[0]

    def _get_embedding_info(self) -> dict[str, Any]:
        p = self._pick_embedding_provider()
        if p is None:
            return {"available": False, "id": None, "model": None, "dim": None}
        meta = p.meta() if callable(getattr(p, "meta", None)) else None
        pid = getattr(meta, "id", None) or getattr(p, "id", None)
        model = getattr(meta, "model", None) or getattr(p, "model_name", None)
        dim = None
        if callable(getattr(p, "get_dim", None)):
            try:
                dim = p.get_dim()
            except Exception:
                dim = None
        return {"available": True, "id": pid, "model": model, "dim": dim}

    async def _embed_query(self, text: str) -> list[float] | None:
        p = self._pick_embedding_provider()
        if p is None:
            return None
        vec = await p.get_embedding(text)
        return list(vec) if vec else None

    def _register_llm_tools(self) -> None:
        expose_fuzzy = bool(cfg_get(self.config, "strategy.expose_fuzzy_tool", False))
        specs = [
            spec
            for spec in TOOL_SPECS
            if expose_fuzzy or spec["name"] != "yuri_fuzzy_find"
        ]
        tools = [
            _build_function_tool(spec, self.dispatcher, self._is_event_allowed)
            for spec in specs
        ]
        self.context.add_llm_tools(*tools)
        self._registered_tool_names = [t.name for t in tools]
        logger.info(
            f"yuridb: 已注册 {len(tools)} 个 LLM 工具：{', '.join(self._registered_tool_names)}"
        )

    # ---- 可选：注入精简搜索/防剧透策略（非白名单群自动跳过以省 Token） ----
    @filter.on_llm_request()
    async def inject_search_strategy(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        if not self._registered_tool_names:
            return
        if not bool(cfg_get(self.config, "strategy.inject_prompt", True)):
            return
        if not self.db.is_ready:
            return
        if not self._is_event_allowed(event, channel="llm"):
            return
        prompt_text = self.store.get_strategy_override() or COMPACT_SEARCH_STRATEGY
        if prompt_text not in (req.system_prompt or ""):
            sep = "\n\n" if req.system_prompt else ""
            req.system_prompt = (req.system_prompt or "") + sep + prompt_text

    # ---- 免 Token 群聊快捷指令 ----
    @filter.command_group("yuri")
    def yuri(self):
        """YuriDB 百合作品知识库快捷指令。"""
        pass

    @yuri.command("查")
    async def cmd_detail(self, event: AstrMessageEvent, text: GreedyStr = ""):
        """查询某部作品详情（支持简称，不剧透）。用法：/yuri 查 <作品名|简称|ID>"""
        if not self._is_event_allowed(event, channel="command"):
            return
        target = str(text or "").strip()
        if not target:
            yield event.plain_result("用法：/yuri 查 <作品名/简称/ID>\n示例：/yuri 查 周次  或  /yuri 查 小蓝鸟")
            return
        max_chars = clamp_int(cfg_get(self.config, "query.default_detail_max_chars", 1500), 1500, 200, 6000)
        try:
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: get_work_detail(
                    conn,
                    target,
                    sections=["meta", "summary", "tags", "characters"],
                    max_chars=min(max_chars, 600),
                    include_spoiler=False,
                    store=self.store,
                ),
            )
            res = await asyncio.to_thread(self.dispatcher.enrich_detail_with_yuripond, res, target)
            yield event.plain_result(format_work_detail(res))
        except DatabaseNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb detail error: {exc}")
            yield event.plain_result(f"查询失败：{exc}")

    @yuri.command("找")
    async def cmd_find(self, event: AstrMessageEvent, text: GreedyStr = ""):
        """多条件筛选/排雷找作品。用法：/yuri 找 [媒介] [标签...] [-雷点...] [2020+] [8分+]"""
        if not self._is_event_allowed(event, channel="command"):
            return
        raw = str(text or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/yuri 找 <条件...>\n"
                "示例：\n"
                "  /yuri 找 漫画 校园 治愈 -BE -猎奇 2020+ 8分+\n"
                "  /yuri 找 国产 vn 纯百\n"
                "  /yuri 找 魔法少女"
            )
            return
        parsed = parse_find_command_args(raw)
        limit = clamp_int(cfg_get(self.config, "query.default_limit", 8), 8, 1, 20)
        include_non_keep = bool(cfg_get(self.config, "query.include_non_keep", False))
        try:
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: search_works(
                    conn,
                    query=parsed["query"],
                    media_type=parsed["media_type"],
                    region=parsed["region"],
                    yuri_confidence=parsed["yuri_confidence"],
                    tags=parsed["tags"],
                    exclude_tags=parsed["exclude_tags"],
                    year_min=parsed["year_min"],
                    year_max=parsed["year_max"],
                    min_score=parsed["min_score"],
                    sort_by=parsed["sort_by"],
                    limit=limit,
                    include_non_keep=include_non_keep,
                    store=self.store,
                ),
            )
            yield event.plain_result(format_work_list(res, header=f"筛选：{raw}"))
        except DatabaseNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb find error: {exc}")
            yield event.plain_result(f"检索失败：{exc}")

    @yuri.command("模糊")
    async def cmd_fuzzy(self, event: AstrMessageEvent, text: GreedyStr = ""):
        """根据模糊剧情/人设描述反查作品名。用法：/yuri 模糊 <剧情或人设描述>"""
        if not self._is_event_allowed(event, channel="command"):
            return
        desc = str(text or "").strip()
        if not desc:
            yield event.plain_result(
                "用法：/yuri 模糊 <模糊剧情/人设描述>\n"
                "示例：/yuri 模糊 每周五千日元买下同班同学时间 校园拉扯"
            )
            return
        limit = clamp_int(cfg_get(self.config, "query.default_limit", 6), 6, 1, 10)
        try:
            qvec: list[float] | None = None
            if self.vector_index.is_ready:
                try:
                    qvec = await self._embed_query(desc)
                except Exception as exc:
                    logger.warning(f"yuridb fuzzy embed fallback: {exc}")
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: fuzzy_find_works(
                    conn,
                    description=desc,
                    vector_index=self.vector_index,
                    query_vector=qvec,
                    limit=limit,
                ),
            )
            mode_lbl = "混合向量" if res.get("mode") == "hybrid" else "关键词降级"
            yield event.plain_result(format_work_list(res, header=f"模糊寻作({mode_lbl})"))
        except DatabaseNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb fuzzy error: {exc}")
            yield event.plain_result(f"模糊寻作失败：{exc}")

    @yuri.command("相似")
    async def cmd_similar(self, event: AstrMessageEvent, text: GreedyStr = ""):
        """推荐与某部作品风格相似的作品。用法：/yuri 相似 <作品名|简称|ID>"""
        if not self._is_event_allowed(event, channel="command"):
            return
        target = str(text or "").strip()
        if not target:
            yield event.plain_result("用法：/yuri 相似 <作品名/简称/ID>\n示例：/yuri 相似 终将")
            return
        try:
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: recommend_similar(conn, target, limit=6, store=self.store),
            )
            status = res.get("status")
            if status in {"not_found", "ambiguous"}:
                yield event.plain_result(format_work_detail(res))
                return
            t_info = res.get("target") or {}
            items = res.get("items") or []
            if not items:
                yield event.plain_result(f"暂未找到与《{t_info.get('title', target)}》标签相近的作品。")
                return
            lines = [f"✨ 与《{t_info.get('title', target)}》风格相近的作品："]
            for idx, it in enumerate(items, 1):
                sc = f"{it['score']:.1f}/10" if it.get("score") is not None else "暂无评分"
                yr = f"{it['year']}年" if it.get("year") else "年份未知"
                shared = " / ".join(it.get("shared_tags") or [])
                lines.append(
                    f"{idx}. 《{it['title']}》[{yr} · {sc} · 相似度 {it['similarity']:.2f}]"
                )
                if shared:
                    lines.append(f"   共同标签：{shared}")
            yield event.plain_result("\n".join(lines))
        except DatabaseNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb similar error: {exc}")
            yield event.plain_result(f"推荐失败：{exc}")

    @yuri.command("游")
    async def cmd_yuripond(self, event: AstrMessageEvent, text: GreedyStr = ""):
        """YuriPond 百合池 29 维度人工精标排雷筛选。用法：/yuri 游 全女 官中 免费 好评如潮 -AI -NTR"""
        if not self._is_event_allowed(event, channel="command"):
            return
        raw = str(text or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/yuri 游 <条件...>\n"
                "示例：/yuri 游 全女 官中 免费 好评如潮 -AI -NTR\n"
                "支持：全女/主全女、真百/轻百、官中/无官中、国产/海外、免费、"
                "好评如潮/特别好评、全配音/中配/日配、无争议、-AI、-NTR、-扶她 等"
            )
            return
        parsed = parse_yuripond_command_args(raw)
        limit = clamp_int(cfg_get(self.config, "query.default_limit", 6), 6, 1, 15)
        try:
            res = await asyncio.to_thread(
                self.yuripond.run_read,
                lambda conn: filter_yuripond_games(
                    conn,
                    **parsed,
                    limit=limit,
                    store=self.store,
                ),
            )
            yield event.plain_result(format_yuripond_list(res, header=f"百合池：{raw}"))
        except YuriPondNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb yuripond error: {exc}")
            yield event.plain_result(f"百合池筛选失败：{exc}")

    @yuri.command("同步百合池")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_sync_yuripond(self, event: AstrMessageEvent):
        """管理员：从 yuripond.com 一键在线同步最新 29 维度精标百合游戏库并热重载。"""
        yield event.plain_result("正在从 yuripond.com 同步最新精标数据（约 640 KB），请稍候...")
        try:
            stats = await asyncio.to_thread(sync_yuripond_online, self.yuripond.db_path)
            ok, msg = await asyncio.to_thread(self.yuripond.reload)
            yield event.plain_result(
                f"{'✅ ' if ok else '❌ '}同步完成（耗时 {stats['elapsed_ms']} ms）：{msg}\n"
                f"含角色标签 {stats['characters']} 条 · CV 标签 {stats['cvs']} 条 · 体积 {stats['size_mb']} MB"
            )
        except Exception as exc:
            logger.error(f"yuridb sync yuripond error: {exc}")
            yield event.plain_result(f"同步 YuriPond 失败：{exc}")

    @yuri.command("角色")
    async def cmd_character(self, event: AstrMessageEvent, text: GreedyStr = ""):
        """按角色名、声优（CV）或生日（MM-DD）检索角色。用法：/yuri 角色 <名字|CV|MM-DD>"""
        if not self._is_event_allowed(event, channel="command"):
            return
        raw = str(text or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/yuri 角色 <角色名 | 声优CV | 生日MM-DD>\n"
                "示例：/yuri 角色 悠木碧  或  /yuri 角色 02-19"
            )
            return
        try:
            if _BIRTHDAY_RE.fullmatch(raw):
                res = await asyncio.to_thread(
                    self.db.run_read,
                    lambda conn: search_characters(conn, birthday=raw, limit=10),
                )
            else:
                res = await asyncio.to_thread(
                    self.db.run_read,
                    lambda conn: search_characters(conn, query=raw, limit=10),
                )
                res = await asyncio.to_thread(
                    self.dispatcher.merge_yuripond_characters, res, query=raw, limit=10
                )
            yield event.plain_result(format_character_list(res, query_label=raw))
        except DatabaseNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb character error: {exc}")
            yield event.plain_result(f"角色检索失败：{exc}")

    @yuri.command("状态")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看 YuriDB 主库、YuriPond 百合池排雷库与白名单状态。"""
        try:
            stats = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: get_db_stats(conn, self.db.db_path, self.db.file_size_bytes),
            )
            yp_str = "未同步（可用 /yuri 同步百合池 一键拉取）"
            if self.yuripond.is_ready:
                yp_st = await asyncio.to_thread(
                    self.yuripond.run_read,
                    lambda c: get_yuripond_stats(c, self.yuripond.db_path, self.yuripond.file_size_bytes),
                )
                yp_str = (
                    f"已就绪 {yp_st['counts']['games']} 部精标游戏"
                    f"（全女 {yp_st['counts']['all_female']} / 官中 {yp_st['counts']['has_chinese']} / "
                    f"国产 {yp_st['counts']['domestic']}，{yp_st['file_size_mb']} MB）"
                )
            vec = self.vector_index.status()
            acc = self.store.get_access_config()
            vec_str = (
                f"已就绪 {vec['count']}×{vec['dim']} ({vec['file_size_mb']} MB)"
                if vec["ready"]
                else "未加载"
            )
            extra = (
                f"\n百合池排雷库：{yp_str}"
                f"\n模糊向量：{vec_str}"
                f"\n简称词典：{len(self.store.get_effective_aliases())} 条"
                f" · 自定义补录：{len(self.store.list_custom_works())} 条 · 群控模式：{acc['mode']}"
            )
            yield event.plain_result(format_db_stats(stats) + extra)
        except DatabaseNotReadyError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.error(f"yuridb status error: {exc}")
            yield event.plain_result(f"获取状态失败：{exc}")

    @yuri.command("重载")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_reload(self, event: AstrMessageEvent):
        """管理员：重新加载本地 yuridb.sqlite、yuripond.sqlite、模糊向量与配置。"""
        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_yuridb"
        self.db.set_path(resolve_db_path(self.config, data_dir))
        res = await asyncio.to_thread(self.web_service.reload_all)
        lines = [
            f"主库：{'✅ ' if res['db_ok'] else '❌ '}{res['db_message']}",
            f"百合池：{'✅ ' if res['yuripond_ok'] else '⚠️ '}{res['yuripond_message']}",
            f"向量：{'✅ ' if res['vector_ok'] else '⚠️ '}{res['vector_message']}",
            "简称 / 白名单 / 补录配置已重新加载。",
        ]
        yield event.plain_result("\n".join(lines))

    @yuri.command("帮助")
    async def cmd_help(self, event: AstrMessageEvent):
        """显示 YuriDB 百合知识库指令说明。"""
        text = (
            "🌸【YuriDB + YuriPond 百合知识库 v0.4】使用说明\n"
            "\n"
            "【免 Token 快捷指令】\n"
            "/yuri 查 <作品名|简称|ID> — 查详情与人工精标排雷预警（支持 周次/恋人不行/魔裁/小蓝鸟 等）\n"
            "/yuri 游 <条件...> — 百合池 29 维度人工精标排雷找游戏/VN\n"
            "   例：/yuri 游 全女 官中 免费 好评如潮 -AI -NTR\n"
            "/yuri 找 <条件...> — 跨媒介多维筛选/排雷找作品\n"
            "   例：/yuri 找 漫画 校园 治愈 -BE -猎奇 2020+ 8分+\n"
            "/yuri 相似 <作品名|简称|ID> — 找标签风格相近的作品\n"
            "/yuri 角色 <角色名|CV|MM-DD> — 查角色、声优或同日生日（含百合池中/日CV）\n"
            "/yuri 状态 — 查看主库、百合池排雷库与白名单状态\n"
            "/yuri 同步百合池 — 一键从 yuripond.com 在线同步最新精标数据（管理员）\n"
            "/yuri 重载 — 热重载全部本地库与配置（管理员）\n"
            "\n"
            "【自然语言 & WebUI】\n"
            "直接和机器人聊百合作品、精准排雷推荐或模糊剧情寻作即可自动协同联网/本地工具；\n"
            "可在 AstrBot 后台进入 YuriDB 管理页一键同步百合池、维护简称与群白名单。"
        )
        yield event.plain_result(text)

    async def terminate(self):
        for name in self._registered_tool_names:
            try:
                self.context.unregister_llm_tool(name)
            except Exception:
                pass
        self._registered_tool_names.clear()
        self.db.close()
