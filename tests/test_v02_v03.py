"""v0.2 + v0.3 单元测试：简称别名、群聊白名单、自定义补录、WebUI 服务与模糊寻作。"""

from __future__ import annotations

import base64
import gzip
import json
from pathlib import Path

import pytest

from yuridb.db import YuriDBManager
from yuridb.fuzzy import FuzzyVectorIndex, extract_fuzzy_keywords, fuzzy_find_works
from yuridb.query import get_work_detail, search_works
from yuridb.store import YuriStateStore
from yuridb.tools_spec import TOOL_SPECS, YuriToolDispatcher
from yuridb.web_api import YuriWebService


def test_revised_aliases_and_persistence(tmp_path: Path):
    store = YuriStateStore(tmp_path)
    # 核对用户修订的 5 组核心简称与书名号剥离
    assert store.resolve_title_alias("周次") == "我买下了与她的每周密会"
    assert store.resolve_title_alias("《周次》") == "我买下了与她的每周密会"
    assert store.resolve_title_alias("恋人不行") == "我们不可能成为恋人！绝对不行。 (※似乎可行？)"
    assert store.resolve_title_alias("我推恶役") == "我的推是坏人大小姐。"
    assert store.resolve_title_alias("恋死") == "与你相恋到生命尽头"
    assert store.resolve_title_alias("魔裁") == "魔法少女的魔女审判"
    assert store.resolve_title_alias("魔审") == "魔法少女的魔女审判"
    assert store.resolve_title_alias("小蓝鸟") == "莉兹与青鸟"

    # 自定义增删与持久化
    store.set_alias("测试简称", "终将成为你")
    assert store.resolve_title_alias("测试简称") == "终将成为你"
    store.delete_alias("魔审")
    assert store.resolve_title_alias("魔审") == "魔审"

    store2 = YuriStateStore(tmp_path)
    assert store2.resolve_title_alias("测试简称") == "终将成为你"
    assert store2.resolve_title_alias("魔审") == "魔审"


def test_group_whitelist_and_blacklist(tmp_path: Path):
    store = YuriStateStore(tmp_path)
    assert store.is_session_allowed(group_id="10001", channel="llm") is True

    store.update_access_config({
        "mode": "whitelist",
        "groups": "10001, 20002\n30003",
        "allow_private": False,
        "scope_commands": True,
        "scope_llm": True,
    })
    assert store.is_session_allowed(group_id="10001", channel="llm") is True
    assert store.is_session_allowed(group_id="99999", channel="llm") is False
    assert store.is_session_allowed(group_id="99999", channel="command") is False
    assert store.is_session_allowed(is_private=True, channel="llm") is False

    # 切换黑名单 + 仅管控 LLM 不管控指令
    store.update_access_config({
        "mode": "blacklist",
        "groups": ["99999"],
        "allow_private": True,
        "scope_commands": False,
        "scope_llm": True,
    })
    assert store.is_session_allowed(group_id="99999", channel="llm") is False
    assert store.is_session_allowed(group_id="99999", channel="command") is True
    assert store.is_session_allowed(is_private=True, channel="llm") is True


def test_custom_works_search_and_detail(db_manager: YuriDBManager, tmp_path: Path):
    store = YuriStateStore(tmp_path)
    rec = store.upsert_custom_work({
        "title": "夜晚的水母不会游泳",
        "media_type": "anime",
        "year": 2024,
        "score": 7.8,
        "tags": "百合,原创,音乐,青春",
        "description": "涩谷夜晚四名少女组成匿名创作团体 JELEE 的青春群像故事。",
    })
    assert rec["id"].startswith("custom:")

    # 搜得到、查详情直出、排雷生效
    res = db_manager.run_read(
        lambda c: search_works(c, query="夜晚的水母", media_type="anime", store=store)
    )
    assert any(it["title"] == "夜晚的水母不会游泳" for it in res["items"])

    det = db_manager.run_read(
        lambda c: get_work_detail(c, "夜晚的水母不会游泳", store=store)
    )
    assert det["status"] == "ok"
    assert det["meta"]["primary_title"] == "夜晚的水母不会游泳"

    assert store.delete_custom_work(rec["id"]) is True


def test_fuzzy_search_keyword_and_vector_mmap(db_manager: YuriDBManager, tmp_path: Path):
    kws = extract_fuzzy_keywords("记得有个校园辣妹和学生会长同居的漫画叫什么")
    assert "辣妹" in kws or "同居" in kws or "学生会长" in kws

    # 1) 无向量文件时自动降级关键词召回
    vec_idx = FuzzyVectorIndex(tmp_path)
    assert vec_idx.load() is False
    res_kw = db_manager.run_read(
        lambda c: fuzzy_find_works(
            c,
            description="辣妹和黑发学生会长同居",
            vector_index=vec_idx,
            media_type="manga",
        )
    )
    assert res_kw["mode"] == "keyword_only"
    assert any(it["title"] == "柑橘味香气" for it in res_kw["items"])

    # 2) 若环境有 numpy，写入模拟 float16 向量矩阵并测试混合召回 + 排雷
    np = pytest.importorskip("numpy")
    eids = ["ent:yagakimi", "ent:adashima", "ent:baishuang", "ent:kindred"]
    mat = np.zeros((len(eids), 8), dtype=np.float16)
    mat[0, 0] = 1.0  # yagakimi
    mat[1, 1] = 1.0  # adashima
    mat[2, 2] = 1.0  # baishuang (含 BE)
    mat[3, 3] = 1.0  # kindred
    np.save(str(tmp_path / "embeddings_fp16.npy"), mat)
    (tmp_path / "embeddings_meta.json").write_text(
        json.dumps({"model": "@cf/baai/bge-m3", "dim": 8, "count": len(eids), "entity_ids": eids}),
        encoding="utf-8",
    )
    assert vec_idx.load() is True
    assert vec_idx.dim == 8

    # 查询向量指向 ent:baishuang(dim 2)，但排雷排除 BE -> 必须被过滤掉
    q_be = [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    res_excl = db_manager.run_read(
        lambda c: fuzzy_find_works(
            c,
            description="民国少女视觉小说",
            vector_index=vec_idx,
            query_vector=q_be,
            exclude_tags=["BE"],
        )
    )
    assert all(it["entity_id"] != "ent:baishuang" for it in res_excl["items"])

    # 查询向量指向 ent:adashima(dim 1) -> 首条命中安达与岛村
    q_ada = [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    res_hyb = db_manager.run_read(
        lambda c: fuzzy_find_works(
            c,
            description="体育馆二楼翘课打乒乓球",
            vector_index=vec_idx,
            query_vector=q_ada,
        )
    )
    assert res_hyb["mode"] == "hybrid"
    assert res_hyb["items"][0]["entity_id"] == "ent:adashima"


@pytest.mark.asyncio
async def test_web_service_and_6_tools(db_manager: YuriDBManager, sample_db_path: Path, tmp_path: Path):
    assert len(TOOL_SPECS) == 7
    store = YuriStateStore(tmp_path)
    vec_idx = FuzzyVectorIndex(tmp_path)
    cfg: dict = {}

    async def fake_embed(_text: str):
        return None

    svc = YuriWebService(
        db=db_manager,
        store=store,
        vector_index=vec_idx,
        config=cfg,
        embed_fn=fake_embed,
        embedding_info_fn=lambda: {"available": True, "id": "openai_embedding", "model": "@cf/baai/bge-m3", "dim": 1024},
    )

    st = svc.get_status()
    assert st["db_ready"] is True
    assert st["embedding_provider"]["model"] == "@cf/baai/bge-m3"

    # WebUI 保存简称 + 测试命中
    r_alias = svc.save_alias({"alias": "测试终将", "target": "终将成为你"})
    assert r_alias["preview"]["detail"]["status"] == "ok"

    # WebUI 调试搜索
    r_dbg = await svc.debug_search({"mode": "fuzzy", "query": "女校屋顶幽灵牵线纯甜"})
    assert r_dbg["mode"] == "fuzzy"
    assert r_dbg["elapsed_ms"] >= 0

    # WebUI 设置保存与策略覆写
    svc.save_settings({
        "query": {"default_limit": 5},
        "strategy": {"custom_prompt": "自定义策略文本"},
        "fuzzy": {"embedding_provider_id": "openai_embedding"},
    })
    assert svc.get_settings()["query"]["default_limit"] == 5
    assert svc.get_settings()["strategy"]["custom_prompt"] == "自定义策略文本"

    # WebUI 上传 gzipped sqlite 热更新
    gz_bytes = gzip.compress(sample_db_path.read_bytes())
    target_db = tmp_path / "uploaded.sqlite"
    mgr2 = YuriDBManager(target_db)
    svc2 = YuriWebService(db=mgr2, store=store, vector_index=vec_idx, config=cfg)
    up_res = svc2.upload_artifact({
        "filename": "yuridb.sqlite.gz",
        "content_base64": base64.b64encode(gz_bytes).decode("ascii"),
    })
    assert up_res["ok"] is True and mgr2.is_ready is True
    mgr2.close()

    # 6 工具分发器（含简称解析与模糊寻作）
    disp = YuriToolDispatcher(db_manager, store=store, vector_index=vec_idx, embed_fn=fake_embed)
    out_alias = json.loads(await disp.execute("yuri_get_work_detail", id_or_title="终将"))
    assert out_alias["status"] == "ok" and out_alias["meta"]["primary_title"] == "终将成为你"
    out_fuzzy = json.loads(await disp.execute("yuri_fuzzy_find", description="辣妹学生会长同居"))
    assert out_fuzzy["total"] >= 1
