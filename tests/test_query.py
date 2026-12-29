"""核心查询引擎单元测试：筛选、排雷、评分归一、详情防剧透、相似推荐与角色反查。"""

from __future__ import annotations

from yuridb.db import YuriDBManager
from yuridb.query import (
    get_db_stats,
    get_work_detail,
    list_tags,
    recommend_similar,
    score_to_10,
    search_characters,
    search_works,
)


def test_score_to_10_normalization():
    assert score_to_10(8.6) == 8.6
    assert score_to_10(85) == 8.5
    assert score_to_10(88.0) == 8.8
    assert score_to_10(0) is None
    assert score_to_10(None) is None


def test_multi_be_expansion_in_config():
    from yuridb.config import resolve_tag_candidates

    cands = resolve_tag_candidates("BE")
    assert "Bad Ending(s)" in cands
    assert "Only One Bad Ending" in cands
    assert "Bad Endings with Story" in cands


def test_search_works_filters_score_norm_and_dedupe(db_manager: YuriDBManager):
    # 1) 百分制（88 -> 8.8）与十分制（8.6）统一按 10 分制过滤与排序
    res = db_manager.run_read(
        lambda conn: search_works(conn, media_type="漫画", min_score=8.0, sort_by="score")
    )
    titles = [it["title"] for it in res["items"]]
    assert "月光回廊" in titles
    assert "终将成为你" in titles
    assert titles.index("月光回廊") < titles.index("终将成为你")
    # 同一实体 bangumi:134204 / anilist:86218 必须去重
    assert titles.count("终将成为你") == 1
    # 传入百分制 min_score=87 同样自动折算
    res_100 = db_manager.run_read(
        lambda conn: search_works(conn, media_type="manga", min_score=87)
    )
    assert [it["title"] for it in res_100["items"]] == ["月光回廊"]


def test_search_works_entity_level_exclusion_and_purity(db_manager: YuriDBManager):
    # 1) 默认不包含 purity_status='drop' 的高分杂项
    all_res = db_manager.run_read(lambda conn: search_works(conn, limit=20))
    assert all(it["title"] != "非百合杂项作品" for it in all_res["items"])

    # 2) 实体级排雷：ent:split_be 的 bangumi 侧无 BE，仅 vndb 侧有 Bad Ending(s)；排除 BE 时必须整个实体被排除
    no_be = db_manager.run_read(
        lambda conn: search_works(conn, media_type="vn", exclude_tags=["BE"], limit=20)
    )
    no_be_titles = {it["title"] for it in no_be["items"]}
    assert "雪夜孤岛" not in no_be_titles
    assert "寄甡 Symbiotic Love" not in no_be_titles
    assert "Fatal Twelve" not in no_be_titles
    assert "屋上的百合灵" in no_be_titles

    # 3) 国产 + 地区别名
    cn_res = db_manager.run_read(lambda conn: search_works(conn, region="国产"))
    assert [it["title"] for it in cn_res["items"]] == ["寄甡 Symbiotic Love"]


def test_search_works_tag_aliases_and_match_modes(db_manager: YuriDBManager):
    # Sci-Fi -> 科幻，Slice of Life -> 日常
    res_all = db_manager.run_read(
        lambda conn: search_works(conn, tags=["Sci-Fi", "日常"], match_all_tags=True)
    )
    assert [it["title"] for it in res_all["items"]] == ["月光回廊"]

    # AND 无结果时切换 OR (match_all_tags=False) 可召回
    res_none = db_manager.run_read(
        lambda conn: search_works(conn, tags=["科幻", "乐队"], match_all_tags=True)
    )
    assert res_none["total"] == 0
    res_any = db_manager.run_read(
        lambda conn: search_works(conn, tags=["科幻", "乐队"], match_all_tags=False)
    )
    assert res_any["total"] >= 2


def test_get_work_detail_by_title_id_ambiguous_and_spoilers(db_manager: YuriDBManager):
    # 1) 直接传中文名命中，默认不展开角色剧透与维基长剧情
    d = db_manager.run_read(
        lambda conn: get_work_detail(conn, "终将成为你", sections=["meta", "summary", "tags", "characters"])
    )
    assert d["status"] == "ok"
    assert d["meta"]["primary_title"] == "终将成为你"
    assert "bangumi" in d["meta"]["sources"] and "anilist" in d["meta"]["sources"]
    assert d["characters"]
    assert "description" not in d["characters"][0]

    # 2) 开启 include_spoiler + enrichments 可拿完整角色简介与维基剧情
    d_sp = db_manager.run_read(
        lambda conn: get_work_detail(
            conn,
            "ent:yagakimi",
            sections=["characters", "enrichments"],
            include_spoiler=True,
        )
    )
    assert d_sp["characters"][0].get("description")
    assert d_sp["enrichments"]["wikipedia"]["title"] == "终将成为你"

    # 3) 英文名 & work_id 也能直查，并带 BE 预警
    d_be = db_manager.run_read(lambda conn: get_work_detail(conn, "cngal:24"))
    assert d_be["status"] == "ok"
    assert any("Bad Ending" in w for w in d_be["spoiler_warnings"])

    # 4) 重名歧义返回 candidates
    d_amb = db_manager.run_read(lambda conn: get_work_detail(conn, "星之声"))
    assert d_amb["status"] == "ambiguous"
    assert len(d_amb["candidates"]) == 2

    # 5) 不存在返回 not_found
    d_miss = db_manager.run_read(lambda conn: get_work_detail(conn, "绝对不存在的作品XYZ"))
    assert d_miss["status"] == "not_found"


def test_search_characters_filters(db_manager: YuriDBManager):
    # 按角色名
    r1 = db_manager.run_read(lambda conn: search_characters(conn, query="小糸侑"))
    assert r1["total"] == 1
    assert r1["items"][0]["work_title"] == "终将成为你"
    assert r1["items"][0]["cv"] == "高田忧希"

    # 按 CV
    r2 = db_manager.run_read(lambda conn: search_characters(conn, cv="龟娘"))
    assert r2["total"] == 1
    assert r2["items"][0]["work_title"] == "寄甡 Symbiotic Love"

    # 按生日（支持 M-D / MM-DD / YYYY-MM-DD）
    r3 = db_manager.run_read(lambda conn: search_characters(conn, birthday="2-19"))
    assert r3["total"] == 1
    assert r3["items"][0]["name"] == "七海灯子"

    # 非法生日
    r_bad = db_manager.run_read(lambda conn: search_characters(conn, birthday="99-99"))
    assert "error" in r_bad

    # drop 作品角色不泄露
    r_drop = db_manager.run_read(lambda conn: search_characters(conn, query="过滤测试角色"))
    assert r_drop["total"] == 0


def test_list_tags_recommend_similar_and_stats(db_manager: YuriDBManager, sample_db_path):
    tags_end = db_manager.run_read(lambda conn: list_tags(conn, category="ending"))
    tag_names = [it["tag"] for it in tags_end["items"]]
    assert "Only Good Endings" in tag_names
    assert "Bad Ending(s)" in tag_names

    # 相似推荐：屋上的百合灵（女校+校园+日常+治愈+恋爱）应优先推荐花吻在上/安达与岛村/终将成为你，且不含自身
    sim = db_manager.run_read(
        lambda conn: recommend_similar(conn, "屋上的百合灵", exclude_tags=["BE"])
    )
    assert sim["status"] == "ok"
    sim_titles = [it["title"] for it in sim["items"]]
    assert "屋上的百合灵" not in sim_titles
    assert len(sim_titles) >= 2
    assert "寄甡 Symbiotic Love" not in sim_titles

    stats = db_manager.run_read(
        lambda conn: get_db_stats(conn, sample_db_path, db_manager.file_size_bytes)
    )
    assert stats["counts"]["works"] >= 12
    assert stats["counts"]["keep_works"] < stats["counts"]["works"]
    assert stats["file_size_mb"] is not None


def test_score_sort_dampens_low_vote_noise():
    from yuridb.query import _score_sort_value

    # 未开播/极少票的 9.0 分（votes=3）应低于真实高票佳作 8.5 分（votes=2000）
    low_vote_9 = _score_sort_value(9.0, votes=3, popularity=3)
    real_hit_85 = _score_sort_value(8.5, votes=2000, popularity=2000)
    assert low_vote_9 < real_hit_85

    # 正常高口碑小众作（votes=60, score=8.8）仍可高于 8.5 分热门作
    niche_gem_88 = _score_sort_value(8.8, votes=60, popularity=60)
    assert niche_gem_88 > real_hit_85


def test_default_extreme_nsfw_filter(tmp_path):
    from yuridb.builder import build_sqlite_database

    db_path = tmp_path / "nsfw_test.sqlite"
    works = [
        {
            "id": "vndb:v1",
            "source": "vndb",
            "media_type": "vn",
            "title": "正常校园百合",
            "year": 2023,
            "score": 7.8,
            "votes": 100,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "tags": ["校园", "百合"],
        },
        {
            "id": "vndb:v2",
            "source": "vndb",
            "media_type": "vn",
            "title": "重口触手测试作",
            "year": 2023,
            "score": 8.0,
            "votes": 100,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "tags": ["校园", "Protagonist with Tentacles"],
        },
    ]
    build_sqlite_database(db_path, entities=[], works=works)
    mgr = YuriDBManager(db_path)
    ok, msg = mgr.reload()
    assert ok, msg
    res_filtered = mgr.run_read(lambda c: search_works(c, tags=["校园"], sort_by="score"))
    assert [it["title"] for it in res_filtered["items"]] == ["正常校园百合"]
    res_raw = mgr.run_read(lambda c: search_works(c, tags=["校园"], sort_by="score", filter_extreme_nsfw=False))
    assert len(res_raw["items"]) == 2
