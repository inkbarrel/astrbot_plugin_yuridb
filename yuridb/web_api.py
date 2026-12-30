"""YuriDB AstrBot 内置 WebUI 后端 API（通过 context.register_web_api 注册）。

核心业务逻辑封装在纯 Python 的 YuriWebService 中，不依赖 astrbot，可完整单测；
register_web_routes() 仅做薄适配，挂载到 `/api/plug/astrbot_plugin_yuridb/...`。
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import os
import time
from collections.abc import Awaitable, Callable
from functools import wraps
from pathlib import Path
from typing import Any

from yuridb.config import cfg_get, clamp_int
from yuridb.db import DatabaseNotReadyError, YuriDBManager
from yuridb.fuzzy import FuzzyVectorIndex, fuzzy_find_works
from yuridb.query import (
    get_db_stats,
    get_work_detail,
    search_characters,
    search_works,
)
from yuridb.store import YuriStateStore
from yuridb.strategy import COMPACT_SEARCH_STRATEGY
from yuridb.yuripond import (
    YuriPondManager,
    YuriPondNotReadyError,
    filter_yuripond_games,
    find_yuripond_for_titles,
    get_yuripond_stats,
    search_yuripond_characters,
    sync_yuripond_online,
)

PLUGIN_NAME = "astrbot_plugin_yuridb"
MAX_UPLOAD_BYTES = 120 * 1024 * 1024  # 120 MB 上限，保护树莓派内存与 SD 卡


class YuriWebService:
    """无框架依赖的 WebUI 业务服务层。"""

    def __init__(
        self,
        *,
        db: YuriDBManager,
        store: YuriStateStore,
        vector_index: FuzzyVectorIndex,
        config: Any,
        save_config_cb: Callable[[], None] | None = None,
        embed_fn: Callable[[str], Awaitable[list[float] | None]] | None = None,
        embedding_info_fn: Callable[[], dict[str, Any]] | None = None,
        yuripond: YuriPondManager | None = None,
    ) -> None:
        self.db = db
        self.store = store
        self.vector_index = vector_index
        self.config = config
        self._save_config_cb = save_config_cb
        self._embed_fn = embed_fn
        self._embedding_info_fn = embedding_info_fn
        self.yuripond = yuripond

    def get_status(self) -> dict[str, Any]:
        db_stats: dict[str, Any] | None = None
        db_error: str | None = None
        try:
            db_stats = self.db.run_read(
                lambda conn: get_db_stats(conn, self.db.db_path, self.db.file_size_bytes)
            )
        except Exception as exc:
            db_error = str(exc)

        yp_stats: dict[str, Any] = {"ready": False, "last_error": None}
        if self.yuripond is not None:
            if self.yuripond.is_ready:
                try:
                    yp_stats = self.yuripond.run_read(
                        lambda c: get_yuripond_stats(c, self.yuripond.db_path, self.yuripond.file_size_bytes)
                    )
                except Exception as exc:
                    yp_stats = {"ready": False, "last_error": str(exc)}
            else:
                yp_stats = {"ready": False, "last_error": self.yuripond.last_error}

        return {
            "plugin": PLUGIN_NAME,
            "db_ready": self.db.is_ready,
            "db_error": db_error or self.db.last_error,
            "db": db_stats,
            "yuripond": yp_stats,
            "vector": self.vector_index.status(),
            "embedding_provider": self._embedding_info_fn() if self._embedding_info_fn else None,
            "aliases_count": len(self.store.get_effective_aliases()),
            "custom_works_count": len(self.store.list_custom_works()),
            "access": self.store.get_access_config(),
        }

    def list_aliases(self) -> dict[str, Any]:
        return {"items": self.store.list_aliases_detail()}

    def save_alias(self, payload: dict[str, Any]) -> dict[str, Any]:
        alias = str(payload.get("alias") or "").strip()
        target = str(payload.get("target") or "").strip()
        saved = self.store.set_alias(alias, target)
        preview = self.test_alias({"query": alias})
        return {"saved": saved, "preview": preview}

    def delete_alias(self, payload: dict[str, Any]) -> dict[str, Any]:
        alias = str(payload.get("alias") or "").strip()
        ok = self.store.delete_alias(alias)
        return {"deleted": ok, "alias": alias}

    def test_alias(self, payload: dict[str, Any]) -> dict[str, Any]:
        q = str(payload.get("query") or "").strip()
        resolved_title = self.store.resolve_title_alias(q)
        detail: dict[str, Any] | None = None
        if q and self.db.is_ready:
            try:
                detail = self.db.run_read(
                    lambda conn: get_work_detail(
                        conn,
                        q,
                        sections=["meta", "tags"],
                        max_chars=300,
                        store=self.store,
                    )
                )
            except Exception as exc:
                detail = {"status": "error", "error": str(exc)}
        return {"input": q, "resolved_title": resolved_title, "detail": detail}

    def get_access(self) -> dict[str, Any]:
        return self.store.get_access_config()

    def save_access(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.store.update_access_config(payload)

    def get_settings(self) -> dict[str, Any]:
        return {
            "db": {"path": str(cfg_get(self.config, "db.path", "") or "")},
            "query": {
                "default_limit": clamp_int(cfg_get(self.config, "query.default_limit", 8), 8, 1, 20),
                "default_detail_max_chars": clamp_int(
                    cfg_get(self.config, "query.default_detail_max_chars", 1500), 1500, 200, 6000
                ),
                "include_non_keep": bool(cfg_get(self.config, "query.include_non_keep", False)),
                "filter_extreme_nsfw": bool(cfg_get(self.config, "query.filter_extreme_nsfw", True)),
            },
            "strategy": {
                "enable_llm_tools": bool(cfg_get(self.config, "strategy.enable_llm_tools", True)),
                "expose_fuzzy_tool": bool(cfg_get(self.config, "strategy.expose_fuzzy_tool", False)),
                "inject_prompt": bool(cfg_get(self.config, "strategy.inject_prompt", True)),
                "custom_prompt": self.store.get_strategy_override(),
                "default_prompt": COMPACT_SEARCH_STRATEGY,
            },
            "fuzzy": {
                "enable": bool(cfg_get(self.config, "fuzzy.enable", True)),
                "embedding_provider_id": str(cfg_get(self.config, "fuzzy.embedding_provider_id", "") or ""),
            },
        }

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        def _set_nested(group: str, key: str, val: Any) -> None:
            if isinstance(self.config, dict):
                grp = self.config.get(group)
                if not isinstance(grp, dict):
                    grp = {}
                    self.config[group] = grp
                grp[key] = val

        if isinstance(payload.get("db"), dict) and "path" in payload["db"]:
            _set_nested("db", "path", str(payload["db"]["path"] or "").strip())
        if isinstance(payload.get("query"), dict):
            q = payload["query"]
            if "default_limit" in q:
                _set_nested("query", "default_limit", clamp_int(q["default_limit"], 8, 1, 20))
            if "default_detail_max_chars" in q:
                _set_nested(
                    "query",
                    "default_detail_max_chars",
                    clamp_int(q["default_detail_max_chars"], 1500, 200, 6000),
                )
            if "include_non_keep" in q:
                _set_nested("query", "include_non_keep", bool(q["include_non_keep"]))
            if "filter_extreme_nsfw" in q:
                _set_nested("query", "filter_extreme_nsfw", bool(q["filter_extreme_nsfw"]))
        if isinstance(payload.get("strategy"), dict):
            st = payload["strategy"]
            if "enable_llm_tools" in st:
                _set_nested("strategy", "enable_llm_tools", bool(st["enable_llm_tools"]))
            if "expose_fuzzy_tool" in st:
                _set_nested("strategy", "expose_fuzzy_tool", bool(st["expose_fuzzy_tool"]))
            if "inject_prompt" in st:
                _set_nested("strategy", "inject_prompt", bool(st["inject_prompt"]))
            if "custom_prompt" in st:
                self.store.set_strategy_override(str(st["custom_prompt"] or ""))
        if isinstance(payload.get("fuzzy"), dict):
            fz = payload["fuzzy"]
            if "enable" in fz:
                _set_nested("fuzzy", "enable", bool(fz["enable"]))
            if "embedding_provider_id" in fz:
                _set_nested("fuzzy", "embedding_provider_id", str(fz["embedding_provider_id"] or "").strip())

        if self._save_config_cb is not None:
            self._save_config_cb()
        return self.get_settings()

    def list_custom_works(self) -> dict[str, Any]:
        return {"items": self.store.list_custom_works()}

    def save_custom_work(self, payload: dict[str, Any]) -> dict[str, Any]:
        rec = self.store.upsert_custom_work(payload)
        return {"saved": rec}

    def delete_custom_work(self, payload: dict[str, Any]) -> dict[str, Any]:
        wid = str(payload.get("id") or "").strip()
        return {"deleted": self.store.delete_custom_work(wid), "id": wid}

    async def debug_search(self, payload: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        mode = str(payload.get("mode") or "works").strip().lower()

        if mode == "fuzzy":
            desc = str(payload.get("query") or payload.get("description") or "").strip()
            qvec: list[float] | None = None
            if desc and self._embed_fn is not None and self.vector_index.is_ready:
                try:
                    qvec = await self._embed_fn(desc)
                except Exception:
                    qvec = None
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: fuzzy_find_works(
                    conn,
                    description=desc,
                    vector_index=self.vector_index,
                    query_vector=qvec,
                    media_type=payload.get("media_type") or None,
                    region=payload.get("region") or None,
                    exclude_tags=payload.get("exclude_tags") or None,
                    year_min=int(payload["year_min"]) if payload.get("year_min") else None,
                    limit=clamp_int(payload.get("limit", 8), 8, 1, 15),
                ),
            )
        elif mode == "yuripond":
            if self.yuripond is None or not self.yuripond.is_ready:
                raise YuriPondNotReadyError("YuriPond 百合池排雷库尚未同步，请先点击总览页「一键同步百合池官网」")
            res = await asyncio.to_thread(
                self.yuripond.run_read,
                lambda conn: filter_yuripond_games(
                    conn,
                    query=str(payload.get("query") or "").strip() or None,
                    yuri_nature=payload.get("yuri_nature") or None,
                    female_ratio=payload.get("female_ratio") or None,
                    has_chinese=payload.get("has_chinese") if payload.get("has_chinese") not in (None, "") else None,
                    region=payload.get("region") or None,
                    category=payload.get("category") or None,
                    platform=payload.get("platform") or None,
                    release_status=payload.get("release_status") or None,
                    rating=payload.get("rating") or None,
                    free_only=bool(payload.get("free_only", False)),
                    tags=payload.get("tags") or None,
                    exclude_tags=payload.get("exclude_tags") or None,
                    exclude_controversial=bool(payload.get("exclude_controversial", False)),
                    exclude_ai=bool(payload.get("exclude_ai", False)),
                    year_min=int(payload["year_min"]) if payload.get("year_min") else None,
                    sort_by=str(payload.get("sort_by") or "rating"),
                    limit=clamp_int(payload.get("limit", 10), 10, 1, 20),
                    store=self.store,
                ),
            )
        elif mode == "detail":
            target = str(payload.get("query") or "").strip()
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: get_work_detail(
                    conn,
                    target,
                    sections=["meta", "summary", "tags", "characters"],
                    include_spoiler=bool(payload.get("include_spoiler", False)),
                    store=self.store,
                ),
            )
            if self.yuripond is not None and self.yuripond.is_ready and res.get("status") == "ok":
                meta = res.get("meta") or {}
                titles = [
                    meta.get("primary_title"),
                    meta.get("title_zh"),
                    meta.get("title_orig"),
                    meta.get("title_en"),
                    target,
                ]
                yp_card = await asyncio.to_thread(
                    self.yuripond.run_read, lambda c: find_yuripond_for_titles(c, titles)
                )
                if yp_card:
                    res["yuripond_profile"] = yp_card
        elif mode == "characters":
            q = str(payload.get("query") or "").strip() or None
            cv = str(payload.get("cv") or "").strip() or None
            bday = str(payload.get("birthday") or "").strip() or None
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: search_characters(
                    conn,
                    query=q,
                    cv=cv,
                    birthday=bday,
                    limit=clamp_int(payload.get("limit", 10), 10, 1, 30),
                ),
            )
            if self.yuripond is not None and self.yuripond.is_ready and not bday and (q or cv):
                lim = clamp_int(payload.get("limit", 10), 10, 1, 30)
                yp_chars = await asyncio.to_thread(
                    self.yuripond.run_read, lambda c: search_yuripond_characters(c, query=q, cv=cv, limit=lim)
                )
                if yp_chars:
                    items = list(res.get("items") or [])
                    seen = {(str(i.get("name") or "").lower(), str(i.get("work_title") or "").lower()) for i in items}
                    added = 0
                    for yc in yp_chars:
                        k = (str(yc.get("name") or "").lower(), str(yc.get("work_title") or "").lower())
                        if k not in seen:
                            seen.add(k)
                            items.append(yc)
                            added += 1
                    res["items"] = items[:lim]
                    res["total"] = int(res.get("total", 0)) + added
        else:
            res = await asyncio.to_thread(
                self.db.run_read,
                lambda conn: search_works(
                    conn,
                    query=str(payload.get("query") or "").strip() or None,
                    media_type=payload.get("media_type") or None,
                    region=payload.get("region") or None,
                    yuri_confidence=payload.get("yuri_confidence") or None,
                    tags=payload.get("tags") or None,
                    exclude_tags=payload.get("exclude_tags") or None,
                    match_all_tags=bool(payload.get("match_all_tags", True)),
                    year_min=int(payload["year_min"]) if payload.get("year_min") else None,
                    min_score=float(payload["min_score"]) if payload.get("min_score") else None,
                    sort_by=str(payload.get("sort_by") or "relevance"),
                    limit=clamp_int(payload.get("limit", 8), 8, 1, 20),
                    filter_extreme_nsfw=bool(cfg_get(self.config, "query.filter_extreme_nsfw", True)),
                    store=self.store,
                ),
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"elapsed_ms": elapsed_ms, "mode": mode, "result": res}

    def reload_all(self) -> dict[str, Any]:
        self.store.reload()
        ok_db, msg_db = self.db.reload()
        ok_vec, msg_vec = self.vector_index.reload()
        ok_yp, msg_yp = (
            self.yuripond.reload() if self.yuripond is not None else (False, "未启用 YuriPond 模块")
        )
        return {
            "db_ok": ok_db,
            "db_message": msg_db,
            "yuripond_ok": ok_yp,
            "yuripond_message": msg_yp,
            "vector_ok": ok_vec,
            "vector_message": msg_vec,
        }

    def sync_yuripond(self) -> dict[str, Any]:
        if self.yuripond is None:
            raise ValueError("YuriPond 管理器未初始化")
        stats = sync_yuripond_online(self.yuripond.db_path)
        ok, msg = self.yuripond.reload()
        return {"ok": ok, "message": msg, "stats": stats}

    def upload_artifact(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收前端 base64 上传的数据库(.sqlite/.sqlite.gz)或向量文件(.npy/.json)并原子替换。"""
        filename = Path(str(payload.get("filename") or "")).name
        b64_data = str(payload.get("content_base64") or "")
        if not filename or not b64_data:
            raise ValueError("缺少 filename 或 content_base64")
        raw = base64.b64decode(b64_data)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise ValueError(f"文件超过大小限制（最大 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB）")

        data_dir = self.store.data_dir
        if filename.endswith(".sqlite.gz") or filename.endswith(".sqlite"):
            is_yp = "yuripond" in filename.lower()
            target = (self.yuripond.db_path if is_yp and self.yuripond is not None else self.db.db_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".sqlite.upload.tmp")
            try:
                content = gzip.decompress(raw) if filename.endswith(".gz") else raw
                tmp.write_bytes(content)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
            if is_yp and self.yuripond is not None:
                ok, msg = self.yuripond.reload(target)
                if not ok:
                    raise ValueError(f"上传的 YuriPond SQLite 校验失败：{msg}")
                return {"kind": "yuripond_sqlite", "ok": True, "message": msg}
            ok, msg = self.db.reload(target)
            if not ok:
                raise ValueError(f"上传的 SQLite 校验失败：{msg}")
            return {"kind": "sqlite", "ok": True, "message": msg}

        if filename == "embeddings_fp16.npy":
            target = data_dir / "embeddings_fp16.npy"
            tmp = target.with_suffix(".npy.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, target)
            ok, msg = self.vector_index.reload()
            return {"kind": "embeddings_npy", "ok": ok, "message": msg}

        if filename == "embeddings_meta.json":
            target = data_dir / "embeddings_meta.json"
            tmp = target.with_suffix(".json.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, target)
            ok, msg = self.vector_index.reload()
            return {"kind": "embeddings_meta", "ok": ok, "message": msg}

        raise ValueError(
            "不支持的文件名，请上传 yuridb.sqlite / yuridb.sqlite.gz / "
            "embeddings_fp16.npy / embeddings_meta.json"
        )


def register_web_routes(context: Any, service: YuriWebService, logger: Any) -> bool:
    """将 YuriWebService 注册到 AstrBot 内置认证 Dashboard（/api/plug/astrbot_plugin_yuridb/...）。"""
    if not hasattr(context, "register_web_api"):
        logger.warning("yuridb: 当前 AstrBot 版本不支持 register_web_api，跳过 WebUI 路由注册")
        return False

    from astrbot.api.web import error_response, json_response, request

    def _wrap(fn: Callable[..., Awaitable[Any]]):
        @wraps(fn)
        async def _handler(*_args: Any, **_kwargs: Any):
            try:
                return await fn()
            except (DatabaseNotReadyError, YuriPondNotReadyError) as exc:
                return error_response(str(exc), status_code=503)
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
            except Exception as exc:
                logger.error(f"yuridb web api error in {fn.__name__}: {exc}", exc_info=True)
                return error_response(str(exc), status_code=500)

        return _handler

    async def _read_json() -> dict[str, Any]:
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return payload

    def _reg(method: str, sub_path: str, handler: Callable[..., Awaitable[Any]]) -> None:
        context.register_web_api(
            f"/{PLUGIN_NAME}{sub_path}",
            _wrap(handler),
            [method],
            f"YuriDB WebUI: {sub_path}",
        )

    @_reg_helper("GET", "/status", _reg)
    async def api_status():
        data = await asyncio.to_thread(service.get_status)
        return json_response(data)

    @_reg_helper("GET", "/aliases", _reg)
    async def api_aliases_list():
        return json_response(service.list_aliases())

    @_reg_helper("POST", "/aliases/save", _reg)
    async def api_aliases_save():
        body = await _read_json()
        data = await asyncio.to_thread(service.save_alias, body)
        return json_response(data)

    @_reg_helper("POST", "/aliases/delete", _reg)
    async def api_aliases_delete():
        body = await _read_json()
        return json_response(service.delete_alias(body))

    @_reg_helper("POST", "/aliases/test", _reg)
    async def api_aliases_test():
        body = await _read_json()
        data = await asyncio.to_thread(service.test_alias, body)
        return json_response(data)

    @_reg_helper("GET", "/access", _reg)
    async def api_access_get():
        return json_response(service.get_access())

    @_reg_helper("POST", "/access/save", _reg)
    async def api_access_save():
        body = await _read_json()
        return json_response(service.save_access(body))

    @_reg_helper("GET", "/settings", _reg)
    async def api_settings_get():
        return json_response(service.get_settings())

    @_reg_helper("POST", "/settings/save", _reg)
    async def api_settings_save():
        body = await _read_json()
        return json_response(service.save_settings(body))

    @_reg_helper("GET", "/custom-works", _reg)
    async def api_custom_list():
        return json_response(service.list_custom_works())

    @_reg_helper("POST", "/custom-works/save", _reg)
    async def api_custom_save():
        body = await _read_json()
        return json_response(service.save_custom_work(body))

    @_reg_helper("POST", "/custom-works/delete", _reg)
    async def api_custom_delete():
        body = await _read_json()
        return json_response(service.delete_custom_work(body))

    @_reg_helper("POST", "/search", _reg)
    async def api_search():
        body = await _read_json()
        data = await service.debug_search(body)
        return json_response(data)

    @_reg_helper("POST", "/reload", _reg)
    async def api_reload():
        data = await asyncio.to_thread(service.reload_all)
        return json_response(data)

    @_reg_helper("POST", "/sync-yuripond", _reg)
    async def api_sync_yuripond():
        data = await asyncio.to_thread(service.sync_yuripond)
        return json_response(data)

    @_reg_helper("POST", "/upload-db", _reg)
    async def api_upload():
        body = await _read_json()
        data = await asyncio.to_thread(service.upload_artifact, body)
        return json_response(data)

    logger.info(f"yuridb: 已注册 WebUI 管理页面 API 路由（/{PLUGIN_NAME}/*）")
    return True


def _reg_helper(method: str, sub_path: str, reg_fn: Callable[..., None]):
    def _dec(fn: Callable[..., Awaitable[Any]]):
        reg_fn(method, sub_path, fn)
        return fn

    return _dec
