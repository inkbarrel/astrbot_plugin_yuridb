"""YuriDB 核心只读查询逻辑（兼容 Akarin-qwq/YuriDB build_sqlite.py 表结构）。"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from yuridb.config import (
    clamp_int,
    normalize_confidence_list,
    normalize_media_type,
    normalize_region,
    resolve_tag_candidates,
)
from yuridb.fts import (
    fts_character_candidates,
    fts_work_candidates,
    like_escape,
    safe_json_loads,
)
from yuridb.store import YuriStateStore

# 主成员源优先级（中文群聊优先中文简介丰富的源）
SOURCE_PRIORITY: dict[str, int] = {
    "bangumi": 0,
    "cngal": 1,
    "yuri-archive": 2,
    "vndb": 3,
    "anilist": 4,
}

# 相似推荐时若目标有其他标签，忽略全库泛化标签以提高区分度
GENERIC_SIMILARITY_TAGS = frozenset({"百合", "Yuri", "GL"})

SPOILER_ENDING_HINTS = ("Bad Ending", "Tragic", "Bittersweet", "BE")

# 默认过滤的极端重口/非正常群聊推荐向 R18 标签（仅在列表检索且用户未主动提及时生效）
DEFAULT_EXTREME_EXCLUDE_TAGS: tuple[str, ...] = (
    "Protagonist with Tentacles",
    "Tentacles",
    "Bestiality",
    "Scat",
    "Necrophilia",
    "Guro",
    "Snuff",
    "Rape",
    "Non-consensual Sexual Content",
)


def score_to_10(score: Any) -> float | None:
    """将库内跨源评分统一折算为 10 分制（AniList/部分源为 0~100，Bangumi/VNDB 为 0~10）。"""
    if score is None:
        return None
    try:
        val = float(score)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    if val > 10.0:
        val = val / 10.0
    return round(val, 2)


def _bayesian_rank_score(score: Any, votes: Any, popularity: Any) -> float:
    """贝叶斯平滑评分（避免 1~2 人打 10 分的冷门条目压过数万人评价的经典作品）。"""
    s10 = score_to_10(score)
    if s10 is None:
        return -1.0
    n = int(votes or 0) or int(popularity or 0)
    if n <= 0:
        return s10 * 0.75
    prior_n = 30.0
    prior_mean = 6.5
    return (n * s10 + prior_n * prior_mean) / (n + prior_n)


def _score_sort_value(score: Any, votes: Any, popularity: Any) -> float:
    """用于 sort_by='score' 的加权评分：压制未播出/极少人投票的高分噪点，同时保留高口碑小众佳作。"""
    s10 = score_to_10(score)
    if s10 is None:
        return -1.0
    n = int(votes or 0) or int(popularity or 0)
    if n <= 0:
        return s10 * 0.72
    if n < 15:
        return (n * s10 + 30.0 * 6.5) / (n + 30.0)
    return (n * s10 + 8.0 * 6.8) / (n + 8.0)


def _truncate(text: str | None, max_chars: int) -> tuple[str | None, bool]:
    if text is None:
        return None, False
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return None, False
    if len(cleaned) <= max_chars:
        return cleaned, False
    return cleaned[:max_chars].rstrip() + "...[截断]", True


def _normalize_birthday(raw: str | None) -> str | None:
    """支持 MM-DD / M-D / YYYY-MM-DD，统一输出 MM-DD。"""
    if not raw:
        return None
    s = raw.strip()
    m = re.fullmatch(r"(?:\d{1,4}-)?(\d{1,2})-(\d{1,2})", s)
    if not m:
        return None
    mo, day = int(m.group(1)), int(m.group(2))
    if not (1 <= mo <= 12 and 1 <= day <= 31):
        return None
    return f"{mo:02d}-{day:02d}"


def _entity_member_ids(conn: sqlite3.Connection, work_id: str, entity_id: str | None) -> list[str]:
    if not entity_id:
        return [work_id]
    rows = conn.execute("SELECT id FROM works WHERE entity_id = ?", (entity_id,)).fetchall()
    return [str(r["id"]) for r in rows] or [work_id]


def _fetch_tags_for_work_ids(
    conn: sqlite3.Connection,
    work_ids: list[str],
) -> dict[str, list[str]]:
    if not work_ids:
        return {"general": [], "ending": [], "plot": []}
    ph = ",".join("?" * len(work_ids))
    rows = conn.execute(
        f"SELECT tag_kind, normalized_tag FROM work_tags WHERE work_id IN ({ph}) "
        "ORDER BY CASE tag_kind WHEN 'ending' THEN 0 WHEN 'plot' THEN 1 ELSE 2 END, normalized_tag",
        work_ids,
    ).fetchall()
    grouped: dict[str, list[str]] = {"general": [], "ending": [], "plot": []}
    for r in rows:
        kind = str(r["tag_kind"])
        tag = str(r["normalized_tag"])
        bucket = grouped.get(kind)
        if bucket is not None and tag not in bucket:
            bucket.append(tag)
    return grouped


def _entity_sources(conn: sqlite3.Connection, entity_id: str | None, fallback_source: str | None) -> list[str]:
    if entity_id:
        row = conn.execute(
            "SELECT sources_json FROM entities WHERE entity_id = ?",
            (entity_id,),
        ).fetchone()
        if row and row["sources_json"]:
            parsed = safe_json_loads(row["sources_json"], {})
            sources = parsed.get("sources") if isinstance(parsed, dict) else None
            if isinstance(sources, list) and sources:
                return [str(s) for s in sources]
    return [fallback_source] if fallback_source else []


def _extract_spoiler_warnings(ending_tags: list[str]) -> list[str]:
    warnings: list[str] = []
    for tag in ending_tags:
        if any(h.lower() in tag.lower() for h in SPOILER_ENDING_HINTS):
            warnings.append(f"含 {tag} 标注")
    return warnings


def _filter_custom_works(
    custom_works: list[dict[str, Any]],
    *,
    query: str | None,
    media_type: str | None,
    region: str | None,
    yuri_confidence: list[str],
    tags: list[str],
    exclude_tags: list[str],
    match_all_tags: bool,
    year_min: int | None,
    year_max: int | None,
    min_score: float | None,
) -> list[dict[str, Any]]:
    """对 WebUI 自定义补充条目执行与主库一致的筛选/排雷逻辑。"""
    hits: list[dict[str, Any]] = []
    q_low = (query or "").strip().lower()
    for w in custom_works:
        if media_type and w.get("media_type") != media_type:
            continue
        if region and str(w.get("region") or "").lower() != region.lower():
            continue
        conf = str(w.get("yuri_confidence") or "high").lower()
        if conf not in yuri_confidence:
            continue
        yr = w.get("year")
        if year_min is not None and (yr is None or int(yr) < year_min):
            continue
        if year_max is not None and (yr is None or int(yr) > year_max):
            continue
        s10 = score_to_10(w.get("score"))
        if min_score is not None and (s10 is None or s10 < min_score):
            continue

        all_w_tags = {
            t.lower()
            for t in [*(w.get("tags") or []), *(w.get("ending_tags") or [])]
            if t
        }
        # 排雷检查
        excluded = False
        for ex in exclude_tags:
            cands = {c.lower() for c in resolve_tag_candidates(ex)}
            if cands & all_w_tags:
                excluded = True
                break
        if excluded:
            continue

        # 包含标签检查
        if tags:
            matched_flags = [
                bool({c.lower() for c in resolve_tag_candidates(rt)} & all_w_tags)
                for rt in tags
            ]
            if match_all_tags and not all(matched_flags):
                continue
            if not match_all_tags and not any(matched_flags):
                continue

        if q_low:
            hay = " ".join(
                str(w.get(k) or "") for k in ("title", "title_original", "title_en", "description")
            ).lower()
            if q_low not in hay and not any(q_low in t for t in all_w_tags):
                continue

        short_desc, _ = _truncate(w.get("description"), 120)
        ending = list(w.get("ending_tags") or [])
        hits.append({
            "entity_id": w["id"],
            "id": w["id"],
            "title": w["title"],
            "title_original": w.get("title_original"),
            "media_type": w.get("media_type"),
            "region": w.get("region"),
            "year": yr,
            "score": s10,
            "yuri_confidence": conf,
            "top_tags": list(w.get("tags") or [])[:5],
            "ending_tags": ending,
            "spoiler_warnings": _extract_spoiler_warnings(ending),
            "short_desc": short_desc,
            "sources": ["custom"],
        })
    return hits


def _find_custom_work_detail(
    custom_works: list[dict[str, Any]],
    raw_input: str,
    resolved_input: str,
) -> dict[str, Any] | None:
    needles = {x.strip().lower() for x in (raw_input, resolved_input) if (x or "").strip()}
    if not needles:
        return None
    for w in custom_works:
        keys = {
            str(w.get(k) or "").strip().lower()
            for k in ("id", "title", "title_original", "title_en")
            if w.get(k)
        }
        if needles & keys:
            ending = list(w.get("ending_tags") or [])
            return {
                "status": "ok",
                "resolved": {
                    "input": raw_input,
                    "entity_id": w["id"],
                    "primary_id": w["id"],
                    "members": [{"id": w["id"], "source": "custom"}],
                },
                "spoiler_warnings": _extract_spoiler_warnings(ending),
                "meta": {
                    "primary_title": w["title"],
                    "title_zh": w["title"],
                    "title_orig": w.get("title_original"),
                    "title_en": w.get("title_en"),
                    "media_type": w.get("media_type"),
                    "region": w.get("region"),
                    "year": w.get("year"),
                    "score": score_to_10(w.get("score")),
                    "yuri_confidence": w.get("yuri_confidence") or "high",
                    "purity_status": "keep",
                    "sources": ["custom"],
                    "urls": list(w.get("urls") or []),
                },
                "summary": w.get("description"),
                "tags": {"general": list(w.get("tags") or []), "ending": ending, "plot": []},
                "characters": [],
            }
    return None


def _build_tag_match_clause(
    raw_tag: str,
    *,
    entity_scope: bool,
) -> tuple[str, list[str]] | None:
    """构造单标签存在性判断子句（支持别名单向展开 + 实体级跨源匹配）。"""
    candidates = resolve_tag_candidates(raw_tag)
    if not candidates:
        return None
    lowered = list(dict.fromkeys(c.lower() for c in candidates))
    ph = ",".join("?" * len(lowered))
    if entity_scope:
        clause = (
            "EXISTS ("
            "  SELECT 1 FROM work_tags t"
            "  JOIN works ws ON ws.id = t.work_id"
            "  WHERE ((w.entity_id IS NOT NULL AND ws.entity_id = w.entity_id)"
            "         OR (w.entity_id IS NULL AND ws.id = w.id))"
            f"   AND (lower(t.normalized_tag) IN ({ph}) OR lower(t.tag) IN ({ph}))"
            ")"
        )
    else:
        clause = (
            "EXISTS ("
            "  SELECT 1 FROM work_tags t"
            "  WHERE t.work_id = w.id"
            f"   AND (lower(t.normalized_tag) IN ({ph}) OR lower(t.tag) IN ({ph}))"
            ")"
        )
    return clause, [*lowered, *lowered]


def search_works(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    media_type: str | None = None,
    region: str | None = None,
    yuri_confidence: list[str] | str | None = None,
    tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    match_all_tags: bool = True,
    year_min: int | None = None,
    year_max: int | None = None,
    min_score: float | None = None,
    dedupe_by_entity: bool = True,
    sort_by: str = "relevance",
    limit: int = 8,
    offset: int = 0,
    include_non_keep: bool = False,
    filter_extreme_nsfw: bool = True,
    store: YuriStateStore | None = None,
) -> dict[str, Any]:
    """多维筛选 + FTS5 检索作品，支持跨源评分归一、简称展开、自定义补充条目与实体级排雷。"""
    limit = clamp_int(limit, 8, 1, 20)
    offset = max(0, int(offset or 0))
    sort_key = sort_by if sort_by in {"relevance", "score", "popularity", "year"} else "relevance"

    # 若 query 命中作品简称表（如“周次”“小蓝鸟”“魔裁”），自动展开为标准标题
    if query and store is not None:
        query = store.resolve_title_alias(query)

    clauses: list[str] = []
    params: list[Any] = []

    if not include_non_keep:
        clauses.append("w.purity_status = 'keep'")

    norm_media = normalize_media_type(media_type)
    if norm_media:
        clauses.append("w.media_type = ?")
        params.append(norm_media)
    elif media_type and media_type.strip():
        clauses.append("lower(w.media_type) = lower(?)")
        params.append(media_type.strip())

    norm_region = normalize_region(region)
    if norm_region:
        clauses.append("lower(COALESCE(w.region, '')) = lower(?)")
        params.append(norm_region)

    conf_list = normalize_confidence_list(yuri_confidence)
    ph_conf = ",".join("?" * len(conf_list))
    clauses.append(f"w.yuri_confidence IN ({ph_conf})")
    params.extend(conf_list)

    if year_min is not None:
        clauses.append("w.year IS NOT NULL AND w.year >= ?")
        params.append(int(year_min))
    if year_max is not None:
        clauses.append("w.year IS NOT NULL AND w.year <= ?")
        params.append(int(year_max))

    norm_min_score = score_to_10(min_score)
    if norm_min_score is not None:
        clauses.append(
            "w.score IS NOT NULL AND "
            "(CASE WHEN w.score > 10.0 THEN w.score / 10.0 ELSE w.score END) >= ?"
        )
        params.append(norm_min_score)

    # 包含标签（实体级匹配：允许同一作品在 Bangumi 标了“校园”、VNDB 标了“治愈”同时命中）
    clean_tags = [str(t).strip() for t in (tags or []) if str(t or "").strip()]
    if clean_tags:
        tag_subclauses: list[str] = []
        tag_params: list[Any] = []
        for rt in clean_tags:
            res = _build_tag_match_clause(rt, entity_scope=True)
            if res:
                tag_subclauses.append(res[0])
                tag_params.extend(res[1])
        if tag_subclauses:
            joiner = " AND " if match_all_tags else " OR "
            clauses.append(f"({joiner.join(tag_subclauses)})")
            params.extend(tag_params)

    # 排除标签（实体级严格排雷：任一同实体源标了雷点即整实体排除）
    clean_excludes = [str(t).strip() for t in (exclude_tags or []) if str(t or "").strip()]
    if filter_extreme_nsfw and not (query or "").strip():
        asked_lower = {t.lower() for t in clean_tags}
        for ext_tag in DEFAULT_EXTREME_EXCLUDE_TAGS:
            if ext_tag.lower() not in asked_lower and ext_tag not in clean_excludes:
                clean_excludes.append(ext_tag)
    for rt in clean_excludes:
        res = _build_tag_match_clause(rt, entity_scope=True)
        if res:
            clauses.append(f"NOT {res[0]}")
            params.extend(res[1])

    where_sql = " AND ".join(clauses) if clauses else "1=1"
    work_cols = (
        "w.rowid, w.id, w.entity_id, w.source, w.media_type, w.region, "
        "w.title, w.title_original, w.title_en, w.year, w.score, w.votes, "
        "w.popularity, w.yuri_confidence, w.purity_status, w.cover_url, w.description"
    )

    tier_map: dict[int, int] = {}
    cleaned_q = (query or "").strip()
    custom_hits: list[dict[str, Any]] = []
    if store is not None:
        custom_hits = _filter_custom_works(
            store.list_custom_works(),
            query=cleaned_q or None,
            media_type=norm_media,
            region=norm_region,
            yuri_confidence=conf_list,
            tags=clean_tags,
            exclude_tags=clean_excludes,
            match_all_tags=match_all_tags,
            year_min=year_min,
            year_max=year_max,
            min_score=norm_min_score,
        )

    if cleaned_q:
        cand_pairs = fts_work_candidates(conn, cleaned_q, include_tag_hits=True)
        if not cand_pairs and not custom_hits:
            return {"total": 0, "items": []}
        tier_map = dict(cand_pairs)
        cand_rowids = [rid for rid, _ in cand_pairs]
        rows: list[sqlite3.Row] = []
        for start in range(0, len(cand_rowids), 400):
            batch = cand_rowids[start : start + 400]
            ph = ",".join("?" * len(batch))
            rows.extend(
                conn.execute(
                    f"SELECT {work_cols} FROM works w WHERE w.rowid IN ({ph}) AND {where_sql}",
                    [*batch, *params],
                ).fetchall()
            )
    else:
        rows = conn.execute(
            f"SELECT {work_cols} FROM works w WHERE {where_sql}",
            params,
        ).fetchall()

    def _row_sort_tuple(row: sqlite3.Row) -> tuple[Any, ...]:
        s10 = score_to_10(row["score"]) or -1.0
        bayes = _bayesian_rank_score(row["score"], row["votes"], row["popularity"])
        weighted_score = _score_sort_value(row["score"], row["votes"], row["popularity"])
        pop = int(row["popularity"] or 0)
        votes = int(row["votes"] or 0)
        yr = int(row["year"] or 0)
        src_prio = SOURCE_PRIORITY.get(str(row["source"] or ""), 99)
        tier = tier_map.get(int(row["rowid"]), 99)
        if sort_key == "score":
            return (-weighted_score, -s10, -votes, -yr, src_prio, str(row["id"]))
        if sort_key == "popularity":
            return (-pop, -votes, -s10, src_prio, str(row["id"]))
        if sort_key == "year":
            return (-yr, -bayes, -pop, src_prio, str(row["id"]))
        # relevance：结合匹配层级 + 贝叶斯平滑评分 + 热度
        if cleaned_q:
            return (tier, -bayes, -pop, -yr, src_prio, str(row["id"]))
        return (-bayes, -pop, -yr, src_prio, str(row["id"]))

    rows.sort(key=_row_sort_tuple)

    # 按实体去重：每组实体优先保留中文源/高分主代表，但保持排序位次
    if dedupe_by_entity:
        deduped: list[sqlite3.Row] = []
        seen_entities: set[str] = set()
        for r in rows:
            key = str(r["entity_id"]) if r["entity_id"] else f"__single__:{r['id']}"
            if key in seen_entities:
                continue
            seen_entities.add(key)
            deduped.append(r)
        rows = deduped

    total = len(rows) + len(custom_hits)
    # 自定义补充条目优先拼在最前（仅 offset == 0 时插入）
    combined_custom = custom_hits[offset : offset + limit]
    rem_offset = max(0, offset - len(custom_hits))
    rem_limit = max(0, limit - len(combined_custom))
    page = rows[rem_offset : rem_offset + rem_limit]

    items: list[dict[str, Any]] = list(combined_custom)
    for r in page:
        ent_id = str(r["entity_id"]) if r["entity_id"] else None
        wid = str(r["id"])
        member_ids = _entity_member_ids(conn, wid, ent_id)
        tag_groups = _fetch_tags_for_work_ids(conn, member_ids)
        # 展示标签优先 plot + general（最多 5 个），结局标签单独列出方便预警
        merged_display_tags = [
            t for t in [*tag_groups["plot"], *tag_groups["general"]]
            if t not in GENERIC_SIMILARITY_TAGS
        ]
        if not merged_display_tags:
            merged_display_tags = list(tag_groups["general"])
        short_desc, _ = _truncate(r["description"], 120)
        # 若跨源实体存在中文标题/简介，优先展示更友好标题
        title = r["title"]
        if ent_id:
            ent_row = conn.execute(
                "SELECT primary_title, title_zh, brief_summary FROM entities WHERE entity_id = ?",
                (ent_id,),
            ).fetchone()
            if ent_row:
                title = ent_row["title_zh"] or ent_row["primary_title"] or title
                if not short_desc and ent_row["brief_summary"]:
                    short_desc, _ = _truncate(ent_row["brief_summary"], 120)

        items.append({
            "entity_id": ent_id,
            "id": wid,
            "title": title,
            "title_original": r["title_original"],
            "media_type": r["media_type"],
            "region": r["region"],
            "year": r["year"],
            "score": score_to_10(r["score"]),
            "yuri_confidence": r["yuri_confidence"],
            "top_tags": merged_display_tags[:5],
            "ending_tags": tag_groups["ending"],
            "spoiler_warnings": _extract_spoiler_warnings(tag_groups["ending"]),
            "short_desc": short_desc,
            "sources": _entity_sources(conn, ent_id, r["source"]),
        })

    return {"total": total, "items": items}


def _resolve_id_or_title(
    conn: sqlite3.Connection,
    id_or_title: str,
) -> dict[str, Any]:
    """解析 entity_id、work_id 或作品名。

    返回:
      {"status": "resolved", "entity_id": ..., "members": [...]}
      {"status": "ambiguous", "candidates": [...]}
      {"status": "not_found"}
    """
    raw = (id_or_title or "").strip()
    if not raw:
        return {"status": "not_found"}

    # 1) entity_id 精确命中
    ent = conn.execute(
        "SELECT entity_id FROM entities WHERE entity_id = ?",
        (raw,),
    ).fetchone()
    if ent:
        members = [
            {"id": str(r["id"]), "source": str(r["source"])}
            for r in conn.execute(
                "SELECT id, source FROM works WHERE entity_id = ? ORDER BY source, id",
                (raw,),
            ).fetchall()
        ]
        return {"status": "resolved", "entity_id": raw, "members": members}

    # 2) work_id 精确命中
    w = conn.execute(
        "SELECT id, entity_id, source FROM works WHERE id = ?",
        (raw,),
    ).fetchone()
    if w:
        ent_id = str(w["entity_id"]) if w["entity_id"] else None
        if ent_id:
            members = [
                {"id": str(r["id"]), "source": str(r["source"])}
                for r in conn.execute(
                    "SELECT id, source FROM works WHERE entity_id = ? ORDER BY source, id",
                    (ent_id,),
                ).fetchall()
            ]
        else:
            members = [{"id": str(w["id"]), "source": str(w["source"])}]
        return {"status": "resolved", "entity_id": ent_id, "members": members}

    # 3) 标题精确匹配（不区分大小写，优先 keep 视图）
    exact_ents = conn.execute(
        "SELECT entity_id, primary_title, media_type, year, score, purity_status "
        "FROM entities "
        "WHERE lower(COALESCE(primary_title, '')) = lower(?) "
        "   OR lower(COALESCE(title_zh, '')) = lower(?) "
        "   OR lower(COALESCE(title_orig, '')) = lower(?) "
        "   OR lower(COALESCE(title_en, '')) = lower(?) "
        "ORDER BY CASE WHEN purity_status = 'keep' THEN 0 ELSE 1 END, "
        "         COALESCE(score, 0) DESC",
        (raw, raw, raw, raw),
    ).fetchall()
    keep_exact = [r for r in exact_ents if r["purity_status"] == "keep"]
    chosen_exact = keep_exact or exact_ents
    if len(chosen_exact) == 1:
        eid = str(chosen_exact[0]["entity_id"])
        members = [
            {"id": str(r["id"]), "source": str(r["source"])}
            for r in conn.execute(
                "SELECT id, source FROM works WHERE entity_id = ? ORDER BY source, id",
                (eid,),
            ).fetchall()
        ]
        return {"status": "resolved", "entity_id": eid, "members": members}
    if len(chosen_exact) > 1:
        return {
            "status": "ambiguous",
            "candidates": [
                {
                    "entity_id": str(r["entity_id"]),
                    "title": r["primary_title"],
                    "media_type": r["media_type"],
                    "year": r["year"],
                    "score": score_to_10(r["score"]),
                }
                for r in chosen_exact[:6]
            ],
        }

    # 4) FTS + LIKE 标题检索（只匹配标题，不混入纯 tag 命中）
    cand_pairs = fts_work_candidates(conn, raw, include_tag_hits=False)
    if not cand_pairs:
        return {"status": "not_found"}

    tier_map = dict(cand_pairs)
    rowids = [rid for rid, _ in cand_pairs]
    rows: list[sqlite3.Row] = []
    for start in range(0, len(rowids), 400):
        batch = rowids[start : start + 400]
        ph = ",".join("?" * len(batch))
        rows.extend(
            conn.execute(
                f"SELECT rowid, id, entity_id, source, title, media_type, year, score, "
                f"votes, popularity, purity_status "
                f"FROM works WHERE rowid IN ({ph}) AND purity_status = 'keep'",
                batch,
            ).fetchall()
        )
    if not rows:
        return {"status": "not_found"}

    # 按实体聚合并按 (tier, 贝叶斯平滑分, 热度) 排序
    by_ent: dict[str, tuple[int, float, int, sqlite3.Row]] = {}
    for r in rows:
        key = str(r["entity_id"]) if r["entity_id"] else f"__single__:{r['id']}"
        tier = tier_map.get(int(r["rowid"]), 99)
        bayes = _bayesian_rank_score(r["score"], r["votes"], r["popularity"])
        pop = int(r["popularity"] or r["votes"] or 0)
        prev = by_ent.get(key)
        if prev is None or (tier, -bayes, -pop) < (prev[0], -prev[1], -prev[2]):
            by_ent[key] = (tier, bayes, pop, r)

    ranked = sorted(by_ent.values(), key=lambda x: (x[0], -x[1], -x[2], str(x[3]["id"])))

    # 只有一个实体，或者有唯一精确标题命中（tier == 0）
    exact_tier0 = [x for x in ranked if x[0] == 0]
    if len(ranked) == 1 or len(exact_tier0) == 1:
        picked = exact_tier0[0][3] if len(exact_tier0) == 1 else ranked[0][3]
        ent_id = str(picked["entity_id"]) if picked["entity_id"] else None
        if ent_id:
            members = [
                {"id": str(r["id"]), "source": str(r["source"])}
                for r in conn.execute(
                    "SELECT id, source FROM works WHERE entity_id = ? ORDER BY source, id",
                    (ent_id,),
                ).fetchall()
            ]
        else:
            members = [{"id": str(picked["id"]), "source": str(picked["source"])}]
        return {"status": "resolved", "entity_id": ent_id, "members": members}

    return {
        "status": "ambiguous",
        "candidates": [
            {
                "entity_id": str(r["entity_id"]) if r["entity_id"] else None,
                "id": str(r["id"]),
                "title": r["title"],
                "media_type": r["media_type"],
                "year": r["year"],
                "score": score_to_10(r["score"]),
            }
            for _, _, _, r in ranked[:6]
        ],
    }


def _pick_primary_member(members: list[dict[str, str]]) -> dict[str, str] | None:
    if not members:
        return None
    return sorted(
        members,
        key=lambda m: (SOURCE_PRIORITY.get(m["source"], 99), m["id"]),
    )[0]


def get_work_detail(
    conn: sqlite3.Connection,
    id_or_title: str,
    *,
    sections: list[str] | None = None,
    max_chars: int = 2000,
    include_spoiler: bool = False,
    store: YuriStateStore | None = None,
) -> dict[str, Any]:
    """按 entity_id / work_id / 作品名(含简称别名) 获取跨源聚合详情，支持 sections 渐进展开与防剧透。"""
    query_target = store.resolve_title_alias(id_or_title) if store is not None else id_or_title

    # 优先检查用户自定义补充条目
    if store is not None:
        custom_hit = _find_custom_work_detail(store.list_custom_works(), id_or_title, query_target)
        if custom_hit is not None:
            return custom_hit

    resolved = _resolve_id_or_title(conn, query_target)
    if resolved["status"] != "resolved":
        return {"status": resolved["status"], "query": id_or_title, **{
            k: v for k, v in resolved.items() if k != "status"
        }}

    max_chars = clamp_int(max_chars, 2000, 200, 6000)
    valid_sections = {"meta", "summary", "tags", "characters", "enrichments", "all_sources"}
    req_sections = [s for s in (sections or ["meta", "summary", "tags"]) if s in valid_sections]
    if not req_sections:
        req_sections = ["meta", "summary", "tags"]

    ent_id: str | None = resolved["entity_id"]
    members: list[dict[str, str]] = resolved["members"]
    member_ids = [m["id"] for m in members]
    primary = _pick_primary_member(members)

    primary_row = (
        conn.execute(
            "SELECT id, source, entity_id, title, title_original, title_en, media_type, region, "
            "year, score, votes, popularity, yuri_confidence, purity_status, format, episodes, "
            "chapters, cover_url, description, raw_json, urls_json "
            "FROM works WHERE id = ?",
            (primary["id"],),
        ).fetchone()
        if primary
        else None
    )
    ent_row = (
        conn.execute(
            "SELECT entity_id, primary_title, title_zh, title_orig, title_en, media_type, region, "
            "year, score, yuri_confidence, purity_status, sources_json, cover_url, brief_summary "
            "FROM entities WHERE entity_id = ?",
            (ent_id,),
        ).fetchone()
        if ent_id
        else None
    )

    tag_groups = _fetch_tags_for_work_ids(conn, member_ids)
    spoiler_warnings = _extract_spoiler_warnings(tag_groups["ending"])

    out: dict[str, Any] = {
        "status": "ok",
        "resolved": {
            "input": id_or_title,
            "entity_id": ent_id,
            "primary_id": primary["id"] if primary else None,
            "members": members,
        },
        "spoiler_warnings": spoiler_warnings,
    }
    truncated: list[str] = []

    if "meta" in req_sections:
        sources = _entity_sources(conn, ent_id, primary["source"] if primary else None)
        # 收集所有源的链接（每源至多 1 条）
        urls: list[str] = []
        for mid in member_ids:
            urow = conn.execute("SELECT urls_json FROM works WHERE id = ?", (mid,)).fetchone()
            parsed_urls = safe_json_loads(urow["urls_json"] if urow else None, [])
            if isinstance(parsed_urls, list):
                for u in parsed_urls:
                    if isinstance(u, str) and u and u not in urls:
                        urls.append(u)
                        break
        out["meta"] = {
            "primary_title": (ent_row["primary_title"] if ent_row else None)
            or (primary_row["title"] if primary_row else None),
            "title_zh": ent_row["title_zh"] if ent_row else None,
            "title_orig": (ent_row["title_orig"] if ent_row else None)
            or (primary_row["title_original"] if primary_row else None),
            "title_en": (ent_row["title_en"] if ent_row else None)
            or (primary_row["title_en"] if primary_row else None),
            "media_type": (ent_row["media_type"] if ent_row else None)
            or (primary_row["media_type"] if primary_row else None),
            "region": (ent_row["region"] if ent_row else None)
            or (primary_row["region"] if primary_row else None),
            "year": (ent_row["year"] if ent_row else None)
            or (primary_row["year"] if primary_row else None),
            "score": score_to_10(
                (ent_row["score"] if ent_row and ent_row["score"] is not None else None)
                or (primary_row["score"] if primary_row else None)
            ),
            "yuri_confidence": (ent_row["yuri_confidence"] if ent_row else None)
            or (primary_row["yuri_confidence"] if primary_row else None),
            "purity_status": (ent_row["purity_status"] if ent_row else None)
            or (primary_row["purity_status"] if primary_row else None),
            "format": primary_row["format"] if primary_row else None,
            "episodes": primary_row["episodes"] if primary_row else None,
            "chapters": primary_row["chapters"] if primary_row else None,
            "sources": sources,
            "urls": urls[:5],
            "cover_url": (ent_row["cover_url"] if ent_row else None)
            or (primary_row["cover_url"] if primary_row else None),
        }

    if "summary" in req_sections:
        desc = (primary_row["description"] if primary_row else None) or (
            ent_row["brief_summary"] if ent_row else None
        )
        # 若主成员缺简介，从其他成员按源优先级补位
        if not desc and len(members) > 1:
            for m in sorted(members, key=lambda x: (SOURCE_PRIORITY.get(x["source"], 99), x["id"])):
                r2 = conn.execute("SELECT description FROM works WHERE id = ?", (m["id"],)).fetchone()
                if r2 and r2["description"]:
                    desc = str(r2["description"])
                    break
        cut, is_cut = _truncate(desc, max_chars)
        if is_cut:
            truncated.append("summary")
        out["summary"] = cut

    if "tags" in req_sections:
        out["tags"] = tag_groups

    if "characters" in req_sections:
        ph = ",".join("?" * len(member_ids))
        crows = conn.execute(
            f"SELECT c.id, c.work_id, w.source, c.name, c.original, c.role, c.cv, "
            f"c.position, c.explicitness, c.mutuality, c.birthday, c.description "
            f"FROM characters c JOIN works w ON w.id = c.work_id "
            f"WHERE c.work_id IN ({ph})",
            member_ids,
        ).fetchall()
        # 去重同一角色（优先保留中文源/含 CV/含关系字段的记录）
        crows_sorted = sorted(
            crows,
            key=lambda r: (
                0 if str(r["role"] or "").lower() in {"main", "primary", "主角"} else 1,
                SOURCE_PRIORITY.get(str(r["source"] or ""), 99),
                str(r["id"]),
            ),
        )
        chars_out: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for r in crows_sorted:
            key_name = (str(r["name"] or r["original"] or r["id"])).strip().lower()
            if key_name in seen_names:
                continue
            seen_names.add(key_name)
            entry: dict[str, Any] = {
                "name": r["name"],
                "original": r["original"],
                "role": r["role"],
                "cv": r["cv"],
                "birthday": r["birthday"],
                "position": r["position"],
                "explicitness": r["explicitness"],
                "mutuality": r["mutuality"],
            }
            if include_spoiler and r["description"]:
                bio, _ = _truncate(str(r["description"]), 200)
                entry["description"] = bio
            chars_out.append({k: v for k, v in entry.items() if v is not None})
            if len(chars_out) >= 15:
                break
        out["characters"] = chars_out
        if not include_spoiler:
            out["characters_note"] = "默认已隐藏角色详细简介以防剧透；如需查看请传 include_spoiler=true。"

    if "enrichments" in req_sections:
        enrich_out: dict[str, Any] = {}
        for m in sorted(members, key=lambda x: (SOURCE_PRIORITY.get(x["source"], 99), x["id"])):
            r_raw = conn.execute("SELECT raw_json FROM works WHERE id = ?", (m["id"],)).fetchone()
            raw_obj = safe_json_loads(r_raw["raw_json"] if r_raw else None, {})
            if not isinstance(raw_obj, dict):
                continue
            enr = raw_obj.get("enrichments")
            if isinstance(enr, dict):
                for src_key in ("wikipedia", "moegirl"):
                    val = enr.get(src_key)
                    if isinstance(val, dict) and src_key not in enrich_out:
                        text_val = val.get("extract") or val.get("plot")
                        if text_val:
                            cut_txt, is_cut = _truncate(str(text_val), max_chars)
                            if is_cut:
                                truncated.append(f"enrichments.{src_key}")
                            enrich_out[src_key] = {
                                "title": val.get("title"),
                                "url": val.get("url"),
                                "text": cut_txt,
                            }
            if raw_obj.get("main_page") and "cngal_main_page" not in enrich_out:
                cut_txt, is_cut = _truncate(str(raw_obj["main_page"]), max_chars)
                if is_cut:
                    truncated.append("enrichments.cngal_main_page")
                enrich_out["cngal_main_page"] = cut_txt
        out["enrichments"] = enrich_out or None

    if "all_sources" in req_sections:
        ph = ",".join("?" * len(member_ids))
        mrows = conn.execute(
            f"SELECT id, source, title, score, purity_status, urls_json "
            f"FROM works WHERE id IN ({ph}) ORDER BY source, id",
            member_ids,
        ).fetchall()
        out["all_sources"] = [
            {
                "id": str(r["id"]),
                "source": r["source"],
                "title": r["title"],
                "score": score_to_10(r["score"]),
                "purity_status": r["purity_status"],
                "urls": safe_json_loads(r["urls_json"], []),
            }
            for r in mrows
        ]

    if truncated:
        out["_truncated_fields"] = truncated
    return out


def search_characters(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    cv: str | None = None,
    role: str | None = None,
    explicitness: str | None = None,
    mutuality: str | None = None,
    birthday: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """按角色名 / CV / 定位 / 生日检索角色（默认仅限 purity_status='keep' 作品）。"""
    limit = clamp_int(limit, 10, 1, 30)

    filters: list[str] = ["w.purity_status = 'keep'"]
    params: list[Any] = []

    if cv and cv.strip():
        filters.append("lower(COALESCE(c.cv, '')) LIKE lower(?) ESCAPE '\\'")
        params.append(f"%{like_escape(cv.strip())}%")
    if role and role.strip():
        filters.append("lower(COALESCE(c.role, '')) = lower(?)")
        params.append(role.strip())
    if explicitness and explicitness.strip():
        filters.append("c.explicitness = ?")
        params.append(explicitness.strip())
    if mutuality and mutuality.strip():
        filters.append("c.mutuality = ?")
        params.append(mutuality.strip())
    if birthday and birthday.strip():
        mmdd = _normalize_birthday(birthday)
        if not mmdd:
            return {"total": 0, "items": [], "error": f"无效的生日格式：{birthday}（请使用 MM-DD，如 02-16）"}
        filters.append("substr(COALESCE(c.birthday, ''), -5) = ?")
        params.append(mmdd)

    where_sql = " AND ".join(filters)
    select_cols = (
        "c.rowid, c.id, c.work_id, c.entity_id, c.name, c.original, c.role, c.cv, "
        "c.position, c.explicitness, c.mutuality, c.birthday, c.description, "
        "w.title AS work_title, w.media_type AS work_media_type, w.score AS work_score"
    )

    tier_map: dict[int, int] = {}
    cleaned_q = (query or "").strip()
    if cleaned_q:
        cand_pairs = fts_character_candidates(conn, cleaned_q)
        if not cand_pairs:
            return {"total": 0, "items": []}
        tier_map = dict(cand_pairs)
        rowids = [rid for rid, _ in cand_pairs]
        rows: list[sqlite3.Row] = []
        for start in range(0, len(rowids), 400):
            batch = rowids[start : start + 400]
            ph = ",".join("?" * len(batch))
            rows.extend(
                conn.execute(
                    f"SELECT {select_cols} FROM characters c "
                    f"JOIN works w ON w.id = c.work_id "
                    f"WHERE c.rowid IN ({ph}) AND {where_sql}",
                    [*batch, *params],
                ).fetchall()
            )
    else:
        rows = conn.execute(
            f"SELECT {select_cols} FROM characters c "
            f"JOIN works w ON w.id = c.work_id "
            f"WHERE {where_sql}",
            params,
        ).fetchall()

    rows.sort(
        key=lambda r: (
            tier_map.get(int(r["rowid"]), 99) if cleaned_q else 0,
            -(score_to_10(r["work_score"]) or -1.0),
            str(r["id"]),
        )
    )

    total = len(rows)
    items: list[dict[str, Any]] = []
    for r in rows[:limit]:
        bio, _ = _truncate(r["description"], 100)
        items.append({
            "id": str(r["id"]),
            "work_id": str(r["work_id"]),
            "entity_id": str(r["entity_id"]) if r["entity_id"] else None,
            "work_title": r["work_title"],
            "work_media_type": r["work_media_type"],
            "name": r["name"],
            "original": r["original"],
            "role": r["role"],
            "cv": r["cv"],
            "position": r["position"],
            "explicitness": r["explicitness"],
            "mutuality": r["mutuality"],
            "birthday": r["birthday"],
            "description": bio,
        })

    return {"total": total, "items": items}


def list_tags(
    conn: sqlite3.Connection,
    *,
    category: str | None = None,
    prefix: str | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    """列出 keep 作品面下频次最高的规范化 tag，方便筛选前核对词表。"""
    limit = clamp_int(limit, 40, 1, 200)
    clauses = ["w.purity_status = 'keep'"]
    params: list[Any] = []

    if category and category.strip() in {"general", "ending", "plot"}:
        clauses.append("t.tag_kind = ?")
        params.append(category.strip())
    if prefix and prefix.strip():
        clauses.append("lower(t.normalized_tag) LIKE lower(?) ESCAPE '\\'")
        params.append(f"{like_escape(prefix.strip())}%")

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"SELECT t.normalized_tag AS tag, t.tag_kind AS kind, COUNT(DISTINCT t.work_id) AS work_count "
        f"FROM work_tags t JOIN works w ON w.id = t.work_id "
        f"WHERE {where_sql} "
        f"GROUP BY t.normalized_tag, t.tag_kind "
        f"ORDER BY work_count DESC, t.normalized_tag ASC "
        f"LIMIT ?",
        [*params, limit],
    ).fetchall()

    return {
        "total_returned": len(rows),
        "items": [
            {"tag": str(r["tag"]), "category": str(r["kind"]), "work_count": int(r["work_count"])}
            for r in rows
        ],
    }


def recommend_similar(
    conn: sqlite3.Connection,
    id_or_title: str,
    *,
    limit: int = 6,
    same_media_only: bool = False,
    exclude_tags: list[str] | None = None,
    store: YuriStateStore | None = None,
) -> dict[str, Any]:
    """基于 normalized_tags(权重1) + plot_tags(权重2) 加权 Jaccard 推荐相似作品。"""
    limit = clamp_int(limit, 6, 1, 20)
    query_target = store.resolve_title_alias(id_or_title) if store is not None else id_or_title
    resolved = _resolve_id_or_title(conn, query_target)
    if resolved["status"] != "resolved":
        return {"status": resolved["status"], "query": id_or_title, **{
            k: v for k, v in resolved.items() if k != "status"
        }}

    ent_id: str | None = resolved["entity_id"]
    members: list[dict[str, str]] = resolved["members"]
    member_ids = {m["id"] for m in members}
    primary = _pick_primary_member(members)
    assert primary is not None

    target_row = conn.execute(
        "SELECT id, entity_id, title, media_type FROM works WHERE id = ?",
        (primary["id"],),
    ).fetchone()
    if not target_row:
        return {"status": "not_found", "query": id_or_title}

    # 汇总目标实体下全部成员的标签权重（plot=2, general=1）
    ph_m = ",".join("?" * len(member_ids))
    t_rows = conn.execute(
        f"SELECT normalized_tag, tag_kind FROM work_tags WHERE work_id IN ({ph_m}) "
        "AND tag_kind IN ('general', 'plot')",
        list(member_ids),
    ).fetchall()
    target_weights: dict[str, int] = {}
    for r in t_rows:
        tag = str(r["normalized_tag"])
        w = 2 if r["tag_kind"] == "plot" else 1
        target_weights[tag] = max(target_weights.get(tag, 0), w)

    # 若除了泛化标签“百合”外还有其他标签，剥离泛化标签避免噪声拉满
    non_generic = {k: v for k, v in target_weights.items() if k not in GENERIC_SIMILARITY_TAGS}
    if non_generic:
        target_weights = non_generic

    if not target_weights:
        return {
            "status": "ok",
            "target": {
                "id": str(target_row["id"]),
                "entity_id": ent_id,
                "title": target_row["title"],
                "media_type": target_row["media_type"],
            },
            "items": [],
        }

    # 候选集：先通过与目标有至少 1 个共同 tag 的 keep 作品缩小范围（树莓派上比扫全表快很多）
    target_tags_list = list(target_weights.keys())
    ph_t = ",".join("?" * len(target_tags_list))
    cand_clauses = ["w.purity_status = 'keep'"]
    cand_params: list[Any] = list(target_tags_list)

    if same_media_only and target_row["media_type"]:
        cand_clauses.append("w.media_type = ?")
        cand_params.append(target_row["media_type"])

    for rt in [str(x).strip() for x in (exclude_tags or []) if str(x or "").strip()]:
        res = _build_tag_match_clause(rt, entity_scope=True)
        if res:
            cand_clauses.append(f"NOT {res[0]}")
            cand_params.extend(res[1])

    cand_rows = conn.execute(
        f"SELECT DISTINCT w.id, w.entity_id, w.title, w.media_type, w.year, w.score "
        f"FROM works w "
        f"JOIN work_tags wt ON wt.work_id = w.id "
        f"WHERE wt.normalized_tag IN ({ph_t}) AND {' AND '.join(cand_clauses)}",
        cand_params,
    ).fetchall()

    cand_map: dict[str, sqlite3.Row] = {}
    for r in cand_rows:
        wid = str(r["id"])
        if wid in member_ids:
            continue
        if ent_id and r["entity_id"] == ent_id:
            continue
        cand_map[wid] = r

    if not cand_map:
        return {
            "status": "ok",
            "target": {
                "id": str(target_row["id"]),
                "entity_id": ent_id,
                "title": target_row["title"],
                "media_type": target_row["media_type"],
            },
            "items": [],
        }

    # 拉取候选作品的标签权重
    cand_weights: dict[str, dict[str, int]] = {}
    cand_ids = list(cand_map.keys())
    for start in range(0, len(cand_ids), 400):
        batch = cand_ids[start : start + 400]
        ph = ",".join("?" * len(batch))
        w_tags = conn.execute(
            f"SELECT work_id, normalized_tag, tag_kind FROM work_tags "
            f"WHERE work_id IN ({ph}) AND tag_kind IN ('general', 'plot')",
            batch,
        ).fetchall()
        for r in w_tags:
            tag = str(r["normalized_tag"])
            if tag in GENERIC_SIMILARITY_TAGS:
                continue
            wid = str(r["work_id"])
            weight = 2 if r["tag_kind"] == "plot" else 1
            d = cand_weights.setdefault(wid, {})
            d[tag] = max(d.get(tag, 0), weight)

    scored: list[dict[str, Any]] = []
    for wid, crow in cand_map.items():
        cw = cand_weights.get(wid)
        if not cw:
            continue
        all_keys = set(target_weights.keys()) | set(cw.keys())
        inter = 0
        union_w = 0
        shared_list: list[str] = []
        for k in all_keys:
            tw = target_weights.get(k)
            vw = cw.get(k)
            if tw is not None and vw is not None:
                inter += min(tw, vw)
                union_w += max(tw, vw)
                shared_list.append(k)
            else:
                union_w += tw if tw is not None else (vw or 0)
        if union_w <= 0 or inter <= 0:
            continue
        sim = round(inter / union_w, 4)
        scored.append({
            "id": wid,
            "entity_id": str(crow["entity_id"]) if crow["entity_id"] else None,
            "title": crow["title"],
            "media_type": crow["media_type"],
            "year": crow["year"],
            "score": score_to_10(crow["score"]),
            "similarity": sim,
            "shared_tags": sorted(shared_list)[:6],
        })

    scored.sort(
        key=lambda x: (-x["similarity"], -len(x["shared_tags"]), -(x["score"] or -1.0), x["id"])
    )

    # 实体去重
    deduped: list[dict[str, Any]] = []
    seen_ent: set[str] = set()
    for item in scored:
        key = item["entity_id"] or f"__single__:{item['id']}"
        if key in seen_ent:
            continue
        seen_ent.add(key)
        deduped.append(item)
        if len(deduped) >= limit:
            break

    return {
        "status": "ok",
        "target": {
            "id": str(target_row["id"]),
            "entity_id": ent_id,
            "title": target_row["title"],
            "media_type": target_row["media_type"],
        },
        "items": deduped,
    }


def get_db_stats(
    conn: sqlite3.Connection,
    db_path: str | Path,
    file_size_bytes: int | None = None,
) -> dict[str, Any]:
    """返回数据库规模分布与同目录 manifest 信息。"""

    def _count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0])

    def _group(sql: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in conn.execute(sql).fetchall():
            out[str(r[0]) if r[0] is not None else "(null)"] = int(r[1])
        return out

    path = Path(db_path)
    manifest = None
    manifest_path = path.parent / "manifest.json"
    if manifest_path.is_file():
        manifest = safe_json_loads(manifest_path.read_text(encoding="utf-8"), None)

    size_bytes = file_size_bytes
    if size_bytes is None and path.is_file():
        size_bytes = path.stat().st_size

    return {
        "db_path": str(path),
        "file_size_mb": round(size_bytes / (1024 * 1024), 2) if size_bytes is not None else None,
        "manifest": manifest,
        "counts": {
            "works": _count("SELECT COUNT(*) FROM works"),
            "entities": _count("SELECT COUNT(*) FROM entities"),
            "characters": _count("SELECT COUNT(*) FROM characters"),
            "work_tags": _count("SELECT COUNT(*) FROM work_tags"),
            "keep_works": _count("SELECT COUNT(*) FROM works WHERE purity_status='keep'"),
            "keep_entities": _count("SELECT COUNT(*) FROM entities WHERE purity_status='keep'"),
        },
        "by_media_type": _group(
            "SELECT media_type, COUNT(*) FROM works WHERE purity_status='keep' GROUP BY media_type"
        ),
        "by_yuri_confidence": _group(
            "SELECT yuri_confidence, COUNT(*) FROM works WHERE purity_status='keep' GROUP BY yuri_confidence"
        ),
        "by_source": _group(
            "SELECT source, COUNT(*) FROM works GROUP BY source"
        ),
    }
