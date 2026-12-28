"""Pytest 共享测试夹具：构建包含各类边界场景的 YuriDB SQLite 测试库。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.build_yuridb_offline import build_sample_dataset  # noqa: E402
from yuridb.builder import build_sqlite_database  # noqa: E402
from yuridb.db import YuriDBManager  # noqa: E402


def _make_extended_dataset():
    entities, works = build_sample_dataset()

    # 边界 1：跨源实体，bangumi 侧无 BE 标签，仅 vndb 侧有 Bad Ending(s) -> 验证实体级严格排雷
    entities.append({
        "entity_id": "ent:split_be",
        "primary_title": "雪夜孤岛",
        "title_zh": "雪夜孤岛",
        "title_orig": "雪夜の孤島",
        "media_type": "vn",
        "year": 2022,
        "score": 8.5,
        "yuri_confidence": "high",
        "purity_status": "keep",
        "sources": ["bangumi", "vndb"],
        "source_ids": ["bangumi:99001", "vndb:v99001"],
    })
    works.append({
        "id": "bangumi:99001",
        "entity_id": "ent:split_be",
        "source": "bangumi",
        "media_type": "vn",
        "title": "雪夜孤岛",
        "title_original": "雪夜の孤島",
        "year": 2022,
        "score": 8.5,
        "yuri_confidence": "high",
        "purity_status": "keep",
        "description": "暴风雪山庄悬疑百合视觉小说。",
        "tags": ["百合", "悬疑", "校园"],
    })
    works.append({
        "id": "vndb:v99001",
        "entity_id": "ent:split_be",
        "source": "vndb",
        "media_type": "vn",
        "title": "Snowy Island",
        "title_original": "雪夜の孤島",
        "year": 2022,
        "score": 8.3,
        "yuri_confidence": "high",
        "purity_status": "keep",
        "description": "Mystery yuri VN with multiple tragic bad endings.",
        "tags": ["Yuri", "Mystery"],
        "ending_tags": ["Bad Ending(s)"],
    })

    # 边界 2：同名歧义作品（两部不同实体都含“星之声”）
    for idx, (mtype, yr) in enumerate((("anime", 2019), ("manga", 2021)), 1):
        eid = f"ent:ambig_{idx}"
        wid = f"bangumi:9910{idx}"
        entities.append({
            "entity_id": eid,
            "primary_title": f"星之声·第{idx}部",
            "title_zh": f"星之声·第{idx}部",
            "media_type": mtype,
            "year": yr,
            "score": 7.5 + idx * 0.2,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["bangumi"],
            "source_ids": [wid],
        })
        works.append({
            "id": wid,
            "entity_id": eid,
            "source": "bangumi",
            "media_type": mtype,
            "title": f"星之声·第{idx}部",
            "year": yr,
            "score": 7.5 + idx * 0.2,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "tags": ["百合", "科幻"],
        })

    # 边界 3：非 keep 作品（purity_status='drop'），默认检索与角色反查都必须过滤掉
    entities.append({
        "entity_id": "ent:dropped",
        "primary_title": "非百合杂项作品",
        "title_zh": "非百合杂项作品",
        "media_type": "anime",
        "year": 2024,
        "score": 9.5,
        "yuri_confidence": "high",
        "purity_status": "drop",
        "sources": ["bangumi"],
        "source_ids": ["bangumi:99999"],
    })
    works.append({
        "id": "bangumi:99999",
        "entity_id": "ent:dropped",
        "source": "bangumi",
        "media_type": "anime",
        "title": "非百合杂项作品",
        "year": 2024,
        "score": 9.5,
        "yuri_confidence": "high",
        "purity_status": "drop",
        "tags": ["百合", "校园"],
        "characters": [
            {"name": "过滤测试角色", "role": "主角", "cv": "过滤测试CV"},
        ],
    })

    # 边界 4：百分制评分作品（AniList 88 分，等价 8.8/10）
    entities.append({
        "entity_id": "ent:anilist_only",
        "primary_title": "月光回廊",
        "title_zh": "月光回廊",
        "title_en": "Moonlight Corridor",
        "media_type": "manga",
        "year": 2024,
        "score": 88,
        "yuri_confidence": "high",
        "purity_status": "keep",
        "sources": ["anilist"],
        "source_ids": ["anilist:777777"],
    })
    works.append({
        "id": "anilist:777777",
        "entity_id": "ent:anilist_only",
        "source": "anilist",
        "media_type": "manga",
        "title": "月光回廊",
        "title_en": "Moonlight Corridor",
        "year": 2024,
        "score": 88,
        "popularity": 12000,
        "yuri_confidence": "high",
        "purity_status": "keep",
        "description": "A heartwarming sci-fi yuri manga.",
        "tags": ["Yuri", "Sci-Fi", "Slice of Life", "治愈"],
    })

    return entities, works


@pytest.fixture(scope="session")
def sample_db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db_file = tmp_path_factory.mktemp("yuridb") / "yuridb.sqlite"
    entities, works = _make_extended_dataset()
    build_sqlite_database(db_file, entities=entities, works=works)
    return db_file


@pytest.fixture()
def db_manager(sample_db_path: Path):
    mgr = YuriDBManager(sample_db_path)
    assert mgr.load() is True
    yield mgr
    mgr.close()
