"""YuriDB FTS5 查询契约实现。

与 Akarin-qwq/YuriDB 的 build_sqlite.py 和 mcp-server/src/query.ts 保持一致：
- works_fts / characters_fts 使用 content='' + detail=none + unicode61 + 按字切分；
- 查询长度 >= 2 时：按非空白字符逐字拆 token 用 AND 连接做 FTS 粗筛，再回表用子串精校；
- 查询长度 < 2 或 FTS 语法异常 / 未命中时，自动回退安全转义的 LIKE 检索。
"""

from __future__ import annotations

import sqlite3
from typing import Any

WORK_TEXT_COLS = ("title", "title_original", "title_en")
CHAR_TEXT_COLS = ("name", "original", "cv")


def like_escape(text: str) -> str:
    """转义 SQL LIKE 通配符（配合 ESCAPE '\\' 使用）。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def query_tokens(query: str) -> list[str]:
    """拆分为所有非空白单字符 token（与 build_sqlite.py split_chars 规则一致）。"""
    return [ch for ch in query if not ch.isspace()]


def build_fts_match_expr(query: str) -> str | None:
    """构建单字 AND 的 FTS5 MATCH 表达式。"""
    tokens = query_tokens(query)
    if not tokens:
        return None
    return " AND ".join(f'"{t.replace(chr(34), chr(34) * 2)}"' for t in tokens)


def _fts_candidate_rowids(
    conn: sqlite3.Connection,
    fts_table: str,
    query: str,
) -> list[int]:
    expr = build_fts_match_expr(query)
    if not expr:
        return []
    try:
        rows = conn.execute(
            f"SELECT rowid FROM {fts_table} WHERE {fts_table} MATCH ?",
            (expr,),
        ).fetchall()
        return [int(r[0]) for r in rows]
    except sqlite3.OperationalError:
        return []


def fts_work_candidates(
    conn: sqlite3.Connection,
    query: str,
    *,
    include_tag_hits: bool = True,
) -> list[tuple[int, int]]:
    """检索 works 候选 rowid，返回 [(rowid, match_tier), ...]。

    match_tier（数值越小优先级越高）：
      0 = 某标题列精确相等（不区分大小写）
      1 = 某标题列包含子串
      2 = FTS 命中了 tags 列（如搜“魔法少女”命中标签）
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return []
    needle = cleaned.lower()
    tokens = query_tokens(cleaned)

    hits: dict[int, int] = {}

    # 1) >=2 字符先走 FTS5 粗筛 + 标题/标签精校
    if len(tokens) >= 2:
        rowids = _fts_candidate_rowids(conn, "works_fts", cleaned)
        if rowids:
            # 分批 IN 查询避免超 SQLite 999 变量上限
            for start in range(0, len(rowids), 500):
                batch = rowids[start : start + 500]
                ph = ",".join("?" * len(batch))
                rows = conn.execute(
                    f"SELECT rowid, id, title, title_original, title_en FROM works WHERE rowid IN ({ph})",
                    batch,
                ).fetchall()
                tag_check_ids: list[tuple[int, str]] = []
                for row in rows:
                    rid = int(row["rowid"])
                    titles = [str(row[c] or "").strip().lower() for c in WORK_TEXT_COLS]
                    if any(t == needle for t in titles if t):
                        hits[rid] = 0
                    elif any(needle in t for t in titles if t):
                        hits[rid] = min(hits.get(rid, 99), 1)
                    elif include_tag_hits:
                        tag_check_ids.append((rid, str(row["id"])))

                if include_tag_hits and tag_check_ids:
                    wid_to_rid = {wid: rid for rid, wid in tag_check_ids}
                    wids = list(wid_to_rid.keys())
                    wph = ",".join("?" * len(wids))
                    like_pat = f"%{like_escape(cleaned)}%"
                    tag_rows = conn.execute(
                        f"SELECT DISTINCT work_id FROM work_tags "
                        f"WHERE work_id IN ({wph}) "
                        f"AND (lower(normalized_tag) LIKE lower(?) ESCAPE '\\' "
                        f"     OR lower(tag) LIKE lower(?) ESCAPE '\\')",
                        [*wids, like_pat, like_pat],
                    ).fetchall()
                    for tr in tag_rows:
                        rid = wid_to_rid[str(tr["work_id"])]
                        hits[rid] = min(hits.get(rid, 99), 2)

    # 2) <2 字符或 FTS 无结果时回退 LIKE 检索（保证标点/短词/特殊字符不漏查）
    if not hits:
        like_pat = f"%{like_escape(cleaned)}%"
        rows = conn.execute(
            "SELECT rowid, title, title_original, title_en FROM works "
            "WHERE lower(COALESCE(title, '')) LIKE lower(?) ESCAPE '\\' "
            "   OR lower(COALESCE(title_original, '')) LIKE lower(?) ESCAPE '\\' "
            "   OR lower(COALESCE(title_en, '')) LIKE lower(?) ESCAPE '\\'",
            (like_pat, like_pat, like_pat),
        ).fetchall()
        for row in rows:
            rid = int(row["rowid"])
            titles = [str(row[c] or "").strip().lower() for c in WORK_TEXT_COLS]
            tier = 0 if any(t == needle for t in titles if t) else 1
            hits[rid] = min(hits.get(rid, 99), tier)

        if not hits and include_tag_hits:
            tag_rows = conn.execute(
                "SELECT DISTINCT w.rowid FROM works w "
                "JOIN work_tags t ON t.work_id = w.id "
                "WHERE lower(t.normalized_tag) LIKE lower(?) ESCAPE '\\' "
                "   OR lower(t.tag) LIKE lower(?) ESCAPE '\\'",
                (like_pat, like_pat),
            ).fetchall()
            for tr in tag_rows:
                hits[int(tr["rowid"])] = 2

    return sorted(hits.items(), key=lambda x: (x[1], x[0]))


def fts_character_candidates(conn: sqlite3.Connection, query: str) -> list[tuple[int, int]]:
    """检索 characters 候选 rowid（name/original/cv），返回 [(rowid, match_tier), ...]。"""
    cleaned = (query or "").strip()
    if not cleaned:
        return []
    needle = cleaned.lower()
    tokens = query_tokens(cleaned)

    hits: dict[int, int] = {}

    if len(tokens) >= 2:
        rowids = _fts_candidate_rowids(conn, "characters_fts", cleaned)
        for start in range(0, len(rowids), 500):
            batch = rowids[start : start + 500]
            ph = ",".join("?" * len(batch))
            rows = conn.execute(
                f"SELECT rowid, name, original, cv FROM characters WHERE rowid IN ({ph})",
                batch,
            ).fetchall()
            for row in rows:
                rid = int(row["rowid"])
                vals = [str(row[c] or "").strip().lower() for c in CHAR_TEXT_COLS]
                if any(v == needle for v in vals if v):
                    hits[rid] = 0
                elif any(needle in v for v in vals if v):
                    hits[rid] = min(hits.get(rid, 99), 1)

    if not hits:
        like_pat = f"%{like_escape(cleaned)}%"
        rows = conn.execute(
            "SELECT rowid, name, original, cv FROM characters "
            "WHERE lower(COALESCE(name, '')) LIKE lower(?) ESCAPE '\\' "
            "   OR lower(COALESCE(original, '')) LIKE lower(?) ESCAPE '\\' "
            "   OR lower(COALESCE(cv, '')) LIKE lower(?) ESCAPE '\\'",
            (like_pat, like_pat, like_pat),
        ).fetchall()
        for row in rows:
            rid = int(row["rowid"])
            vals = [str(row[c] or "").strip().lower() for c in CHAR_TEXT_COLS]
            tier = 0 if any(v == needle for v in vals if v) else 1
            hits[rid] = min(hits.get(rid, 99), tier)

    return sorted(hits.items(), key=lambda x: (x[1], x[0]))


def split_chars_for_fts(text: str | None) -> str:
    """与 YuriDB build_sqlite.py 相同的按字切分函数（用于构建索引/测试夹具）。"""
    return " ".join(text) if text else ""


def safe_json_loads(raw: Any, default: Any = None) -> Any:
    import json

    if raw is None or not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default
