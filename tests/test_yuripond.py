"""YuriPond 百合池 29 维度人工精标排雷库单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from yuridb.db import YuriDBManager
from yuridb.formatter import format_work_detail, format_yuripond_list
from yuridb.fuzzy import FuzzyVectorIndex
from yuridb.store import YuriStateStore
from yuridb.tools_spec import YuriToolDispatcher
from yuridb.web_api import YuriWebService
from yuridb.yuripond import (
    YuriPondManager,
    build_yuripond_sqlite,
    filter_yuripond_games,
    find_yuripond_for_titles,
    get_yuripond_stats,
    parse_games_data_js,
    parse_yuripond_command_args,
    search_yuripond_characters,
)

SAMPLE_GAMES = [
    {
        "id": "101",
        "n": "屋上的百合灵|Kindred Spirits on the Roof",
        "t": "2026-12-30",
        "rd": "2012-03-30",
        "pl": "在女子学园屋顶发生的甜蜜百合恋爱物语。",
        "cat": ["视觉小说"],
        "ply": ["线性叙事"],
        "plt": ["Steam"],
        "end": ["单一结局"],
        "nat": "爱情",
        "fem": "全女",
        "ori": ["百合要素游戏"],
        "rel": ["幼驯染"],
        "ctr": ["未标注争议"],
        "el": ["校园", "日常", "治愈"],
        "drw": ["真人绘画"],
        "vd": ["全配音"],
        "vl": ["日文配音"],
        "vw": ["真人配音"],
        "st": "已发售",
        "yr": "2012",
        "pr": "￥70-80",
        "rt": "好评如潮",
        "reg": "海外",
        "cty": ["日本"],
        "cn": "有",
        "mk": ["Liar-soft"],
        "chr": ["远见结奈", "榎木幸"],
        "cv": ["小野凉子|五行なずな"],
    },
    {
        "id": "102",
        "n": "国产免费纯百测试作",
        "t": "2026-12-28",
        "rd": "2025-05-01",
        "pl": "两个女生在雨夜侦探社共同解开谜团。",
        "cat": ["视觉小说", "AVG"],
        "ply": ["选择取向", "解谜"],
        "plt": ["Steam", "itch"],
        "end": ["多结局"],
        "nat": "爱情",
        "fem": "全女",
        "ori": ["百合要素游戏"],
        "rel": ["可选攻略对象"],
        "ctr": ["未标注争议"],
        "el": ["悬疑", "校园"],
        "drw": ["真人绘画"],
        "vd": ["全配音"],
        "vl": ["普通话配音"],
        "vw": ["真人配音"],
        "st": "已发售",
        "yr": "2025",
        "pr": "免费",
        "rt": "特别好评",
        "reg": "国产",
        "cty": ["中国"],
        "cn": "有",
        "mk": ["测试制作组"],
        "chr": ["林清歌", "苏晚"],
        "cv": ["闲踏梧桐"],
    },
    {
        "id": "103",
        "n": "含AI与争议排雷样本",
        "t": "2026-12-20",
        "rd": "2024-08-01",
        "pl": "带争议设定与 AI 绘画标注的测试作品。",
        "cat": ["视觉小说"],
        "ply": ["选择取向"],
        "plt": ["Steam"],
        "end": ["多结局"],
        "nat": "爱情",
        "fem": "主要角色全女",
        "ori": ["百合要素游戏"],
        "rel": ["NTR", "后宫"],
        "ctr": ["扶她", "有毒关系"],
        "el": ["校园", "暗黑"],
        "drw": ["应用AI技术"],
        "vd": ["部分配音"],
        "vl": ["普通话配音"],
        "vw": ["AI配音"],
        "st": "已发售",
        "yr": "2024",
        "pr": "免费",
        "rt": "好评如潮",
        "reg": "国产",
        "cty": ["中国"],
        "cn": "有",
        "mk": ["雷点组"],
        "chr": ["测试角色C"],
        "cv": [],
    },
]


@pytest.fixture()
def yuripond_manager(tmp_path: Path) -> YuriPondManager:
    js_text = (
        '/* header */\n'
        'var GAMES_META={"source":"2026-12-30_16-05-02","total":3,"fields":[{"k":"fem"}]};\n'
        f"var GAMES={json.dumps(SAMPLE_GAMES, ensure_ascii=False)};\n"
    )
    meta, games = parse_games_data_js(js_text)
    assert len(games) == 3
    db_path = tmp_path / "yuripond.sqlite"
    stats = build_yuripond_sqlite(db_path, meta, games, data_url="https://yuripond.com/pages/games-data.test.js")
    assert stats["games"] == 3
    mgr = YuriPondManager(db_path)
    ok, msg = mgr.reload()
    assert ok, msg
    return mgr


def test_yuripond_strict_filters_and_exclusions(yuripond_manager: YuriPondManager):
    # 1) 全女 + 官中 + 国产 + 免费 + 排除AI + 排除争议
    res = yuripond_manager.run_read(
        lambda c: filter_yuripond_games(
            c,
            female_ratio=["全女"],
            has_chinese=True,
            region="国产",
            free_only=True,
            exclude_controversial=True,
            exclude_ai=True,
        )
    )
    assert [it["title"] for it in res["items"]] == ["国产免费纯百测试作"]

    # 2) 按排雷口语词排除 AI 和 NTR
    res_no_ai = yuripond_manager.run_read(
        lambda c: filter_yuripond_games(c, tags=["校园"], exclude_tags=["AI", "NTR"])
    )
    titles = [it["title"] for it in res_no_ai["items"]]
    assert "含AI与争议排雷样本" not in titles
    assert any(t.startswith("屋上的百合灵") for t in titles)
    assert "国产免费纯百测试作" in titles

    # 3) 中配 + 全配音筛选
    res_voice = yuripond_manager.run_read(
        lambda c: filter_yuripond_games(c, voice_lang="中配", voice_density="全配音", exclude_ai=True)
    )
    assert [it["title"] for it in res_voice["items"]] == ["国产免费纯百测试作"]

    # 4) 统计信息与卡片格式化
    st = yuripond_manager.run_read(
        lambda c: get_yuripond_stats(c, yuripond_manager.db_path, yuripond_manager.file_size_bytes)
    )
    assert st["counts"]["games"] == 3
    assert st["counts"]["controversial"] == 1
    assert st["counts"]["ai_tagged"] == 1

    card_txt = format_yuripond_list(res, header="国产全女免费")
    assert "国产免费纯百测试作" in card_txt
    assert "全女" in card_txt


def test_yuripond_command_parser():
    parsed = parse_yuripond_command_args("全女 官中 免费 好评如潮 国产 中配 悬疑 -AI -NTR 2023+")
    assert parsed["female_ratio"] == ["全女"]
    assert parsed["has_chinese"] is True
    assert parsed["free_only"] is True
    assert parsed["region"] == "国产"
    assert parsed["voice_lang"] == "普通话配音"
    assert parsed["rating"] == ["好评如潮"]
    assert parsed["exclude_ai"] is True
    assert parsed["exclude_tags"] == ["NTR"]
    assert parsed["tags"] == ["悬疑"]
    assert parsed["year_min"] == 2023


def test_yuripond_title_and_character_fusion(db_manager: YuriDBManager, yuripond_manager: YuriPondManager):
    # 标题精准匹配
    card = yuripond_manager.run_read(lambda c: find_yuripond_for_titles(c, ["《屋上的百合灵》"]))
    assert card is not None
    assert card["female_ratio"] == "全女"

    # 中文角色与中配 CV 检索
    ch = yuripond_manager.run_read(lambda c: search_yuripond_characters(c, query="林清歌"))
    assert len(ch) == 1 and ch[0]["work_title"] == "国产免费纯百测试作"
    cv = yuripond_manager.run_read(lambda c: search_yuripond_characters(c, cv="闲踏梧桐"))
    assert len(cv) == 1 and cv[0]["work_title"] == "国产免费纯百测试作"


@pytest.mark.asyncio
async def test_dispatcher_and_web_service_with_yuripond(
    db_manager: YuriDBManager,
    yuripond_manager: YuriPondManager,
    tmp_path: Path,
):
    store = YuriStateStore(tmp_path)
    dispatcher = YuriToolDispatcher(db_manager, store=store, yuripond=yuripond_manager)

    # 1) yuri_filter_yuripond 工具调用
    raw_yp = await dispatcher.execute(
        "yuri_filter_yuripond",
        female_ratio=["全女"],
        has_chinese=True,
        exclude_controversial=True,
        exclude_ai=True,
    )
    data_yp = json.loads(raw_yp)
    assert data_yp["total"] == 2

    # 2) yuri_get_work_detail 自动融合 YuriPond 排雷卡（主库命中《屋上的百合灵》）
    raw_det = await dispatcher.execute("yuri_get_work_detail", id_or_title="屋上的百合灵")
    det = json.loads(raw_det)
    assert det["status"] == "ok"
    assert det["yuripond_profile"]["female_ratio"] == "全女"
    assert "🪷 百合池精标" in format_work_detail(det)

    # 3) 主库未收录但 YuriPond 有收录的国产新游自动回退命中
    raw_fb = await dispatcher.execute("yuri_get_work_detail", id_or_title="国产免费纯百测试作")
    fb = json.loads(raw_fb)
    assert fb["status"] == "ok"
    assert fb["meta"]["sources"] == ["yuripond"]
    assert fb["yuripond_profile"]["region"] == "国产"

    # 4) yuri_search_characters 自动合并 YuriPond 中文角色/CV
    raw_ch = await dispatcher.execute("yuri_search_characters", query="闲踏梧桐")
    ch_res = json.loads(raw_ch)
    assert ch_res["total"] >= 1
    assert any(it["work_title"] == "国产免费纯百测试作" for it in ch_res["items"])

    # 5) WebUI debug_search 支持 yuripond 模式
    svc = YuriWebService(
        db=db_manager,
        store=store,
        vector_index=FuzzyVectorIndex(tmp_path),
        config={},
        yuripond=yuripond_manager,
    )
    st = svc.get_status()
    assert st["yuripond"]["ready"] is True
    assert st["yuripond"]["counts"]["games"] == 3
    dbg = await svc.debug_search({"mode": "yuripond", "region": "国产", "exclude_ai": True})
    assert [it["title"] for it in dbg["result"]["items"]] == ["国产免费纯百测试作"]


@pytest.mark.asyncio
async def test_release_status_list_and_far_estimate_year_sort(tmp_path: Path):
    games = [
        {
            "id": "201",
            "n": "远期画饼Demo",
            "t": "2026-12-20",
            "rd": "2030-12-31",
            "st": "完成Demo",
            "yr": "2027E",
            "reg": "国产",
            "cn": "有",
            "fem": "全女",
            "nat": "爱情",
            "ctr": ["未标注争议"],
        },
        {
            "id": "202",
            "n": "近期定档商品页",
            "t": "2026-12-29",
            "rd": "2026-12-31",
            "st": "完成商品页",
            "yr": "2026",
            "reg": "国产",
            "cn": "有",
            "fem": "全女",
            "nat": "爱情",
            "ctr": ["未标注争议"],
        },
    ]
    db_path = tmp_path / "yp_sort.sqlite"
    build_yuripond_sqlite(db_path, {"source": "test", "total": 2}, games)
    mgr = YuriPondManager(db_path)
    assert mgr.load()
    res = mgr.run_read(
        lambda c: filter_yuripond_games(
            c,
            region="国产",
            release_status=["完成Demo", "完成商品页"],
            sort_by="year",
            limit=5,
        )
    )
    assert [it["title"] for it in res["items"]] == ["近期定档商品页", "远期画饼Demo"]
