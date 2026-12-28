"""FTS5 查询契约单元测试。"""

from __future__ import annotations

from yuridb.db import YuriDBManager
from yuridb.fts import (
    build_fts_match_expr,
    fts_character_candidates,
    fts_work_candidates,
    like_escape,
    query_tokens,
)


def test_query_tokens_and_match_expr():
    assert query_tokens("魔法 少女") == ["魔", "法", "少", "女"]
    assert build_fts_match_expr("魔法少女") == '"魔" AND "法" AND "少" AND "女"'
    assert build_fts_match_expr("   ") is None
    assert like_escape(r"100%_a\b") == r"100\%\_a\\b"


def test_fts_works_multilingual_and_short_queries(db_manager: YuriDBManager):
    def _run(conn):
        # 2 字中文
        hits_2 = fts_work_candidates(conn, "寄甡")
        assert len(hits_2) >= 1
        assert hits_2[0][1] in (0, 1)

        # 多字中文
        hits_zh = fts_work_candidates(conn, "魔法少女")
        assert len(hits_zh) >= 1

        # 日文原名
        hits_ja = fts_work_candidates(conn, "やがて君になる")
        assert len(hits_ja) >= 1
        assert hits_ja[0][1] == 0

        # 英文标题（不区分大小写）
        hits_en = fts_work_candidates(conn, "bloom into you")
        assert len(hits_en) >= 1
        assert hits_en[0][1] == 0

        # 单字回退 LIKE
        hits_1 = fts_work_candidates(conn, "甡")
        assert len(hits_1) >= 1

        # 特殊 SQL 通配符不误匹配全库
        hits_wild = fts_work_candidates(conn, "%%%")
        assert hits_wild == []

    db_manager.run_read(_run)


def test_fts_characters_name_and_cv(db_manager: YuriDBManager):
    def _run(conn):
        assert len(fts_character_candidates(conn, "晓美焰")) >= 1
        assert len(fts_character_candidates(conn, "悠木碧")) >= 1
        assert len(fts_character_candidates(conn, "龟娘")) >= 1

    db_manager.run_read(_run)
