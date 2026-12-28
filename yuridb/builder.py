"""YuriDB SQLite 构建器（严格对齐 Akarin-qwq/YuriDB pipeline/build/build_sqlite.py 规格）。

供离线构建脚本（scripts/build_yuridb_offline.py）与单元测试夹具共用，确保表结构与 FTS5 契约完全一致。
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from yuridb.config import TAG_ALIAS_GROUPS
from yuridb.fts import split_chars_for_fts

YURIDB_DDL = """
CREATE TABLE entities (
    entity_id       TEXT PRIMARY KEY,
    primary_title   TEXT,
    title_zh        TEXT,
    title_orig      TEXT,
    title_en        TEXT,
    media_type      TEXT,
    region          TEXT,
    year            INTEGER,
    score           REAL,
    yuri_confidence TEXT,
    purity_status   TEXT,
    source_count    INTEGER,
    sources_json    TEXT,
    cover_url       TEXT,
    brief_summary   TEXT
) WITHOUT ROWID;

CREATE TABLE works (
    id              TEXT PRIMARY KEY,
    entity_id       TEXT,
    source          TEXT,
    media_type      TEXT,
    region          TEXT,
    title           TEXT,
    title_original  TEXT,
    title_en        TEXT,
    year            INTEGER,
    score           REAL,
    votes           INTEGER,
    popularity      INTEGER,
    yuri_confidence TEXT,
    purity_status   TEXT,
    format          TEXT,
    episodes        INTEGER,
    chapters        INTEGER,
    urls_json       TEXT,
    cover_url       TEXT,
    description     TEXT,
    raw_json        TEXT
);

CREATE INDEX idx_works_purity ON works(purity_status);
CREATE INDEX idx_works_media  ON works(media_type);
CREATE INDEX idx_works_conf   ON works(yuri_confidence);
CREATE INDEX idx_works_entity ON works(entity_id);

CREATE TABLE work_tags (
    work_id        TEXT NOT NULL,
    tag            TEXT NOT NULL,
    normalized_tag TEXT NOT NULL,
    tag_kind       TEXT NOT NULL CHECK (tag_kind IN ('general','ending','plot')),
    PRIMARY KEY (work_id, tag_kind, tag)
) WITHOUT ROWID;

CREATE INDEX idx_work_tags_norm ON work_tags(normalized_tag, work_id);

CREATE TABLE characters (
    id           TEXT PRIMARY KEY,
    work_id      TEXT NOT NULL,
    entity_id    TEXT,
    name         TEXT,
    original     TEXT,
    role         TEXT,
    cv           TEXT,
    position     TEXT,
    explicitness TEXT,
    mutuality    TEXT,
    birthday     TEXT,
    description  TEXT
);

CREATE INDEX idx_characters_work   ON characters(work_id);
CREATE INDEX idx_characters_entity ON characters(entity_id);
CREATE INDEX idx_characters_bday   ON characters(birthday);

CREATE VIRTUAL TABLE works_fts USING fts5(
    title, title_original, title_en, tags,
    content='', tokenize='unicode61', detail=none
);

CREATE VIRTUAL TABLE characters_fts USING fts5(
    name, original, cv,
    content='', tokenize='unicode61', detail=none
);

CREATE VIEW v_keep AS SELECT * FROM works WHERE purity_status='keep';
CREATE VIEW v_keep_entities AS SELECT * FROM entities WHERE purity_status='keep';
CREATE VIEW v_keep_characters AS SELECT * FROM characters
    WHERE work_id IN (SELECT id FROM works WHERE purity_status='keep');
CREATE VIEW v_keep_tags AS SELECT * FROM work_tags
    WHERE work_id IN (SELECT id FROM works WHERE purity_status='keep');
"""

_VARIANT_TO_CANONICAL: dict[str, str] = {}
for _can, _vars in TAG_ALIAS_GROUPS:
    _VARIANT_TO_CANONICAL[_can.lower()] = _can
    for _v in _vars:
        _VARIANT_TO_CANONICAL[_v.lower()] = _can


def normalize_tag_value(tag: str) -> str:
    cleaned = tag.strip()
    return _VARIANT_TO_CANONICAL.get(cleaned.lower(), cleaned)


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _clean_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _clean_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def build_sqlite_database(
    output_path: str | Path,
    *,
    entities: list[dict[str, Any]],
    works: list[dict[str, Any]],
    write_gzip: bool = False,
) -> dict[str, Any]:
    """将 entities 与 works 列表构建为严格合规的 yuridb.sqlite（含 FTS5 索引）。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()

    conn = sqlite3.connect(str(tmp))
    try:
        conn.executescript(
            "PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA temp_store = MEMORY;"
        )
        conn.executescript(YURIDB_DDL)
        cur = conn.cursor()

        # 1) entities
        ent_rows = []
        for e in entities:
            sources = e.get("sources") or []
            source_ids = e.get("source_ids") or []
            ent_rows.append((
                str(e["entity_id"]),
                _clean_str(e.get("primary_title") or e.get("title")),
                _clean_str(e.get("title_zh") or e.get("title")),
                _clean_str(e.get("title_orig") or e.get("title_original")),
                _clean_str(e.get("title_en")),
                _clean_str(e.get("media_type")),
                _clean_str(e.get("region")),
                _clean_int(e.get("year")),
                _clean_float(e.get("score")),
                _clean_str(e.get("yuri_confidence") or "medium"),
                _clean_str(e.get("purity_status") or "keep"),
                len(source_ids) or len(sources) or 1,
                json.dumps({"sources": sources, "source_ids": source_ids}, ensure_ascii=False),
                _clean_str(e.get("cover_url")),
                _clean_str(e.get("brief_summary")),
            ))
        cur.executemany(
            "INSERT INTO entities(entity_id, primary_title, title_zh, title_orig, title_en, "
            "media_type, region, year, score, yuri_confidence, purity_status, source_count, "
            "sources_json, cover_url, brief_summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ent_rows,
        )

        # 2) works + work_tags + characters + FTS
        tag_count = 0
        char_count = 0
        for w in works:
            wid = str(w["id"])
            ent_id = _clean_str(w.get("entity_id"))
            title = _clean_str(w.get("title"))
            title_orig = _clean_str(w.get("title_original"))
            title_en = _clean_str(w.get("title_en"))
            desc = _clean_str(
                w.get("description") or w.get("summary") or w.get("full_description")
            )
            urls = w.get("urls") or []
            raw_extra = w.get("raw_extra")
            if raw_extra is None:
                raw_extra = {}
                if w.get("enrichments"):
                    raw_extra["enrichments"] = w["enrichments"]
                if w.get("main_page"):
                    raw_extra["main_page"] = w["main_page"]
                if w.get("production_groups"):
                    raw_extra["production_groups"] = w["production_groups"]
            raw_json = json.dumps(raw_extra, ensure_ascii=False) if raw_extra else None

            cur.execute(
                "INSERT INTO works(id, entity_id, source, media_type, region, title, title_original, "
                "title_en, year, score, votes, popularity, yuri_confidence, purity_status, format, "
                "episodes, chapters, urls_json, cover_url, description, raw_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    wid,
                    ent_id,
                    _clean_str(w.get("source")),
                    _clean_str(w.get("media_type")),
                    _clean_str(w.get("region")),
                    title,
                    title_orig,
                    title_en,
                    _clean_int(w.get("year")),
                    _clean_float(w.get("score")),
                    _clean_int(w.get("votes")),
                    _clean_int(w.get("popularity")),
                    _clean_str(w.get("yuri_confidence") or "medium"),
                    _clean_str(w.get("purity_status") or "keep"),
                    _clean_str(w.get("format")),
                    _clean_int(w.get("episodes")),
                    _clean_int(w.get("chapters")),
                    json.dumps(urls, ensure_ascii=False) if urls else None,
                    _clean_str(w.get("cover_url")),
                    desc,
                    raw_json,
                ),
            )
            work_rowid = cur.lastrowid

            # tags
            norm_tags_for_fts: list[str] = []
            tag_rows: list[tuple[str, str, str, str]] = []
            seen_tk: set[tuple[str, str]] = set()
            for kind, key in (("general", "tags"), ("ending", "ending_tags"), ("plot", "plot_tags")):
                for raw_t in w.get(key) or []:
                    t_clean = _clean_str(raw_t)
                    if not t_clean or (kind, t_clean) in seen_tk:
                        continue
                    seen_tk.add((kind, t_clean))
                    norm = normalize_tag_value(t_clean)
                    tag_rows.append((wid, t_clean, norm, kind))
                    if norm not in norm_tags_for_fts:
                        norm_tags_for_fts.append(norm)
            if tag_rows:
                cur.executemany(
                    "INSERT INTO work_tags(work_id, tag, normalized_tag, tag_kind) VALUES (?,?,?,?)",
                    tag_rows,
                )
                tag_count += len(tag_rows)

            cur.execute(
                "INSERT INTO works_fts(rowid, title, title_original, title_en, tags) VALUES (?,?,?,?,?)",
                (
                    work_rowid,
                    split_chars_for_fts(title),
                    split_chars_for_fts(title_orig),
                    split_chars_for_fts(title_en),
                    split_chars_for_fts(" ".join(norm_tags_for_fts)),
                ),
            )

            # characters
            for idx, ch in enumerate(w.get("characters") or []):
                cid = _clean_str(ch.get("id")) or f"{wid}::{idx}"
                cname = _clean_str(ch.get("name"))
                corig = _clean_str(ch.get("original"))
                ccv = _clean_str(ch.get("cv"))
                cur.execute(
                    "INSERT INTO characters(id, work_id, entity_id, name, original, role, cv, "
                    "position, explicitness, mutuality, birthday, description) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        wid,
                        ent_id,
                        cname,
                        corig,
                        _clean_str(ch.get("role")),
                        ccv,
                        _clean_str(ch.get("position")),
                        _clean_str(ch.get("explicitness")),
                        _clean_str(ch.get("mutuality")),
                        _clean_str(ch.get("birthday")),
                        _clean_str(ch.get("description")),
                    ),
                )
                char_rowid = cur.lastrowid
                cur.execute(
                    "INSERT INTO characters_fts(rowid, name, original, cv) VALUES (?,?,?,?)",
                    (
                        char_rowid,
                        split_chars_for_fts(cname),
                        split_chars_for_fts(corig),
                        split_chars_for_fts(ccv),
                    ),
                )
                char_count += 1

        conn.commit()
        conn.execute("VACUUM;")
    finally:
        conn.close()

    os.replace(tmp, out)
    gz_path = None
    if write_gzip:
        gz_path = out.with_suffix(out.suffix + ".gz")
        with open(out, "rb") as f_in, gzip.open(gz_path, "wb", compresslevel=9) as f_out:
            shutil.copyfileobj(f_in, f_out)

    return {
        "db_path": str(out),
        "gz_path": str(gz_path) if gz_path else None,
        "size_bytes": out.stat().st_size,
        "entities": len(entities),
        "works": len(works),
        "work_tags": tag_count,
        "characters": char_count,
    }
