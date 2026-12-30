"""格式化器、命令参数解析、Tool 分发器、热重载与 SKILL.md 规范测试。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.build_yuridb_offline import build_sample_dataset
from yuridb.builder import build_sqlite_database
from yuridb.db import DatabaseNotReadyError, YuriDBManager
from yuridb.formatter import (
    format_character_list,
    format_db_stats,
    format_work_detail,
    format_work_list,
    parse_find_command_args,
)
from yuridb.query import get_db_stats, get_work_detail, search_characters, search_works
from yuridb.tools_spec import TOOL_SPECS, YuriToolDispatcher, resolve_db_path


def test_resolve_db_path(tmp_path: Path):
    assert resolve_db_path({}, tmp_path) == tmp_path / "yuridb.sqlite"
    custom = tmp_path / "custom.sqlite"
    assert resolve_db_path({"db": {"path": str(custom)}}, tmp_path) == custom


def test_parse_find_command_args():
    p = parse_find_command_args("漫画 校园 治愈 -BE -猎奇 2020+ 8分+ 纯百")
    assert p["media_type"] == "manga"
    assert p["tags"] == ["校园", "治愈"]
    assert p["exclude_tags"] == ["BE", "猎奇"]
    assert p["year_min"] == 2020
    assert p["year_max"] is None
    assert p["min_score"] == 8.0
    assert p["yuri_confidence"] == ["high"]
    assert p["query"] is None

    p2 = parse_find_command_args("国产 vn 2020-2024 按评分 寄甡")
    assert p2["region"] == "CN"
    assert p2["media_type"] == "vn"
    assert p2["year_min"] == 2020 and p2["year_max"] == 2024
    assert p2["sort_by"] == "score"
    assert p2["query"] == "寄甡"


def test_formatters_output(db_manager: YuriDBManager, sample_db_path: Path):
    list_res = db_manager.run_read(lambda conn: search_works(conn, media_type="anime"))
    txt_list = format_work_list(list_res, header="动画")
    assert "魔法少女小圆" in txt_list

    det_res = db_manager.run_read(lambda conn: get_work_detail(conn, "寄甡 Symbiotic Love"))
    txt_det = format_work_detail(det_res)
    assert "寄甡" in txt_det
    assert "Bad Ending" in txt_det

    char_res = db_manager.run_read(lambda conn: search_characters(conn, query="高松灯"))
    txt_char = format_character_list(char_res, query_label="高松灯")
    assert "高松灯" in txt_char and "羊宫妃那" in txt_char

    stats = db_manager.run_read(lambda conn: get_db_stats(conn, sample_db_path))
    txt_stats = format_db_stats(stats)
    assert "YuriDB" in txt_stats and "有效面" in txt_stats


@pytest.mark.asyncio
async def test_tool_dispatcher_and_coercion(db_manager: YuriDBManager):
    dispatcher = YuriToolDispatcher(db_manager)
    assert len(TOOL_SPECS) == 7

    # 模型把数组误传为逗号字符串时应自动容错
    raw = await dispatcher.execute(
        "yuri_search_works",
        media_type="manga",
        tags="校园,治愈",
        exclude_tags="BE、猎奇",
        min_score="8.0",
    )
    data = json.loads(raw)
    assert data["total"] >= 1
    assert any(it["title"] == "终将成为你" for it in data["items"])

    raw_det = await dispatcher.execute("yuri_get_work_detail", id_or_title="Bloom Into You")
    det = json.loads(raw_det)
    assert det["status"] == "ok" and det["meta"]["primary_title"] == "终将成为你"

    raw_char = await dispatcher.execute("yuri_search_characters", cv="悠木碧")
    ch = json.loads(raw_char)
    assert ch["total"] == 1 and ch["items"][0]["name"] == "鹿目圆"

    raw_sim = await dispatcher.execute("yuri_recommend_similar", id_or_title="屋上的百合灵")
    sim = json.loads(raw_sim)
    assert sim["status"] == "ok" and len(sim["items"]) >= 1

    raw_tags = await dispatcher.execute("yuri_list_tags", category="ending")
    tg = json.loads(raw_tags)
    assert tg["total_returned"] >= 2


def test_db_manager_missing_and_atomic_reload(tmp_path: Path):
    missing_path = tmp_path / "missing.sqlite"
    mgr = YuriDBManager(missing_path)
    assert mgr.load() is False
    assert mgr.last_error is not None
    with pytest.raises(DatabaseNotReadyError):
        mgr.run_read(lambda conn: conn.execute("SELECT 1").fetchall())

    # 写入合法库后 reload 成功
    valid_path = tmp_path / "yuridb.sqlite"
    entities, works = build_sample_dataset()
    build_sqlite_database(valid_path, entities=entities, works=works)
    ok, msg = mgr.reload(valid_path)
    assert ok is True and "yuridb.sqlite" in msg
    assert mgr.is_ready is True

    # 尝试 reload 一个损坏文件：必须失败且保持原连接可用
    bad_path = tmp_path / "bad.sqlite"
    bad_path.write_text("not a sqlite database", encoding="utf-8")
    ok_bad, _ = mgr.reload(bad_path)
    assert ok_bad is False
    # 原连接仍可正常查询
    res = mgr.run_read(lambda conn: search_works(conn, query="终将成为你"))
    assert res["total"] >= 1
    mgr.close()


def test_bundled_skill_matches_astrbot_validator():
    """校验内置 skills/yuridb-search/SKILL.md 符合 AstrBot validate_skill.py 规则。"""
    skill_dir = Path(__file__).resolve().parent.parent / "skills" / "yuridb-search"
    assert re.fullmatch(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", skill_dir.name)
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.is_file()
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    assert lines[0].strip() == "---"
    end_idx = next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---")
    fm_lines = lines[1:end_idx]
    fm = {}
    for line in fm_lines:
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    assert fm.get("name") == skill_dir.name
    assert fm.get("description")
    assert set(fm.keys()) == {"name", "description"}
    assert "\n".join(lines[end_idx + 1 :]).strip()
