"""v0.3 极轻量模糊寻作引擎：numpy float16 mmap 向量召回 + jieba 关键词路 + RRF 融合。

专为树莓派 4B（无 GPU / 0 Swap）优化：
- 向量矩阵采用 float16 只读 mmap（7,500 × 1024 维仅 ~14.6 MB 磁盘，页缓存可由内核自动回收）；
- 在线查询向量由 AstrBot 已接入的云端 CF `@cf/baai/bge-m3` Provider 生成，树莓派零本地推理负载；
- 即使向量文件未就绪或云端 Embedding 临时超时，仍自动降级为关键词模糊召回，保证可用性。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from yuridb.config import (
    clamp_int,
    normalize_confidence_list,
    normalize_media_type,
    normalize_region,
)
from yuridb.query import (
    GENERIC_SIMILARITY_TAGS,
    _build_tag_match_clause,
    _entity_member_ids,
    _entity_sources,
    _extract_spoiler_warnings,
    _fetch_tags_for_work_ids,
    _truncate,
    score_to_10,
)

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import jieba  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    jieba = None  # type: ignore[assignment]

_STOPWORDS = frozenset({
    "一个", "一部", "那个", "这个", "什么", "怎么", "好像", "记得", "以前", "看过", "玩过",
    "两个", "女生", "女孩", "少女", "女主", "主角", "百合", "作品", "动画", "漫画", "小说",
    "轻小说", "游戏", "视觉小说", "叫做", "叫啥", "名字", "剧情", "故事", "里面", "有个",
    "一起", "后来", "然后", "因为", "所以", "但是", "就是", "非常", "特别", "感觉", "有点",
    "关于", "讲述", "描写", "主要", "角色", "人物", "世界", "生活", "the", "and", "for", "with",
})


def extract_fuzzy_keywords(text: str, max_terms: int = 12, *, use_jieba: bool = False) -> list[str]:
    """从用户的模糊描述中提取有效检索词（默认零启动开销切词，可选 jieba）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    raw_tokens: list[str] = []
    if use_jieba and jieba is not None:
        raw_tokens = list(jieba.cut_for_search(cleaned))
    else:
        # 零冷启动开销：按常见虚词/标点切段，对较长中文段补 2 字 bigram
        chunks = re.split(r"[\s,，。！？!?、;；:：()（）《》「」的和与在是有个部把被给让叫什么怎么好像记得]+", cleaned)
        for ch in chunks:
            if not ch:
                continue
            if re.fullmatch(r"[\u4e00-\u9fff]{5,}", ch):
                raw_tokens.extend(ch[i : i + 2] for i in range(0, len(ch) - 1, 2))
                raw_tokens.extend(ch[i : i + 2] for i in range(1, len(ch) - 1, 2))
            elif len(ch) >= 2:
                raw_tokens.append(ch)

    seen: set[str] = set()
    out: list[str] = []
    for tok in raw_tokens:
        t = tok.strip()
        if len(t) < 2:
            continue
        low = t.lower()
        if low in _STOPWORDS or low in seen:
            continue
        if re.fullmatch(r"[\W_]+", t):
            continue
        seen.add(low)
        out.append(t)
        if len(out) >= max_terms:
            break
    return out


class FuzzyVectorIndex:
    """只读 mmap float16 向量索引管理器（支持热重载）。"""

    def __init__(self, data_dir: str | Path) -> None:
        self._dir = Path(data_dir)
        self._lock = threading.RLock()
        self._vecs: Any = None
        self._entity_ids: list[str] = []
        self._id_to_row: dict[str, int] = {}
        self._meta: dict[str, Any] = {}
        self._last_error: str | None = None

    @property
    def npy_path(self) -> Path:
        return self._dir / "embeddings_fp16.npy"

    @property
    def meta_path(self) -> Path:
        return self._dir / "embeddings_meta.json"

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._vecs is not None and len(self._entity_ids) > 0

    @property
    def dim(self) -> int:
        with self._lock:
            if self._vecs is None:
                return 0
            return int(self._vecs.shape[1])

    def status(self) -> dict[str, Any]:
        with self._lock:
            size_mb = (
                round(self.npy_path.stat().st_size / (1024 * 1024), 2)
                if self.npy_path.is_file()
                else None
            )
            return {
                "ready": self._vecs is not None and len(self._entity_ids) > 0,
                "numpy_available": np is not None,
                "count": len(self._entity_ids),
                "dim": int(self._vecs.shape[1]) if self._vecs is not None else 0,
                "model": self._meta.get("model"),
                "built_at": self._meta.get("built_at"),
                "file_size_mb": size_mb,
                "last_error": self._last_error,
            }

    def load(self) -> bool:
        with self._lock:
            if np is None:
                self._last_error = "当前环境未安装 numpy，向量模糊检索已降级为关键词模式"
                return False
            if not self.npy_path.is_file() or not self.meta_path.is_file():
                self._vecs = None
                self._entity_ids = []
                self._id_to_row = {}
                self._meta = {}
                self._last_error = "尚未部署 embeddings_fp16.npy / embeddings_meta.json"
                return False
            try:
                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                eids = meta.get("entity_ids")
                if not isinstance(eids, list) or not eids:
                    raise ValueError("embeddings_meta.json 缺少有效的 entity_ids")
                vecs = np.load(str(self.npy_path), mmap_mode="r")
                if vecs.ndim != 2 or vecs.shape[0] != len(eids):
                    raise ValueError(f"向量矩阵形状 {vecs.shape} 与 entity_ids 长度 {len(eids)} 不一致")
                self._vecs = vecs
                self._entity_ids = [str(x) for x in eids]
                self._id_to_row = {eid: idx for idx, eid in enumerate(self._entity_ids)}
                self._meta = {k: v for k, v in meta.items() if k != "entity_ids"}
                self._last_error = None
                return True
            except Exception as exc:
                self._last_error = str(exc)
                return False

    def reload(self) -> tuple[bool, str]:
        ok = self.load()
        if ok:
            st = self.status()
            return True, f"已加载模糊向量索引：{st['count']} 实体 × {st['dim']} 维（{st['file_size_mb']} MB）"
        return False, self._last_error or "加载失败"

    def search_vector(
        self,
        query_vector: list[float],
        *,
        allowed_entity_ids: set[str] | None = None,
        top_k: int = 25,
    ) -> list[tuple[str, float]]:
        """在允许的实体子集上执行归一化余弦点积召回（float16 mmap）。"""
        with self._lock:
            if np is None or self._vecs is None or not self._entity_ids:
                return []
            q = np.asarray(query_vector, dtype=np.float32)
            if q.ndim != 1 or q.shape[0] != self._vecs.shape[1]:
                return []
            norm = float(np.linalg.norm(q))
            if norm <= 1e-12:
                return []
            q = q / norm

            if allowed_entity_ids is not None:
                row_indices = [self._id_to_row[eid] for eid in allowed_entity_ids if eid in self._id_to_row]
                if not row_indices:
                    return []
                idx_arr = np.asarray(row_indices, dtype=np.int64)
                sub_vecs = np.asarray(self._vecs[idx_arr], dtype=np.float32)
                scores = sub_vecs @ q
                k = min(top_k, len(row_indices))
                if k < len(scores):
                    top_local = np.argpartition(scores, -k)[-k:]
                    top_local = top_local[np.argsort(scores[top_local])[::-1]]
                else:
                    top_local = np.argsort(scores)[::-1]
                return [
                    (self._entity_ids[int(idx_arr[i])], round(float(scores[i]), 4))
                    for i in top_local
                    if float(scores[i]) > 0.0
                ]

            scores = np.asarray(self._vecs, dtype=np.float32) @ q
            k = min(top_k, len(scores))
            if k < len(scores):
                top_idx = np.argpartition(scores, -k)[-k:]
                top_idx = top_idx[np.argsort(scores[top_idx])[::-1]]
            else:
                top_idx = np.argsort(scores)[::-1]
            return [
                (self._entity_ids[int(i)], round(float(scores[i]), 4))
                for i in top_idx
                if float(scores[i]) > 0.0
            ]


def _allowed_entities_from_sql(
    conn: sqlite3.Connection,
    *,
    media_type: str | None = None,
    region: str | None = None,
    yuri_confidence: list[str] | str | None = None,
    exclude_tags: list[str] | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
) -> set[str]:
    clauses = ["w.purity_status = 'keep'", "w.entity_id IS NOT NULL"]
    params: list[Any] = []

    norm_media = normalize_media_type(media_type)
    if norm_media:
        clauses.append("w.media_type = ?")
        params.append(norm_media)
    norm_region = normalize_region(region)
    if norm_region:
        clauses.append("lower(COALESCE(w.region, '')) = lower(?)")
        params.append(norm_region)
    if yuri_confidence is not None:
        conf_list = normalize_confidence_list(yuri_confidence)
        ph = ",".join("?" * len(conf_list))
        clauses.append(f"w.yuri_confidence IN ({ph})")
        params.extend(conf_list)
    if year_min is not None:
        clauses.append("w.year IS NOT NULL AND w.year >= ?")
        params.append(int(year_min))
    if year_max is not None:
        clauses.append("w.year IS NOT NULL AND w.year <= ?")
        params.append(int(year_max))
    for rt in [str(x).strip() for x in (exclude_tags or []) if str(x or "").strip()]:
        res = _build_tag_match_clause(rt, entity_scope=True)
        if res:
            clauses.append(f"NOT {res[0]}")
            params.extend(res[1])

    rows = conn.execute(
        f"SELECT DISTINCT w.entity_id FROM works w WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall()
    return {str(r["entity_id"]) for r in rows}


def _keyword_fuzzy_recall(
    conn: sqlite3.Connection,
    keywords: list[str],
    allowed_entity_ids: set[str],
    top_k: int = 25,
) -> dict[str, tuple[float, list[str]]]:
    """在允许的实体集合上做多词加权关键词召回（扫描标题、简介、标签与角色）。"""
    if not keywords or not allowed_entity_ids:
        return {}

    scores: dict[str, float] = {}
    matched_kw: dict[str, list[str]] = {}

    def _add(eid: str, weight: float, kw: str) -> None:
        if eid not in allowed_entity_ids:
            return
        scores[eid] = scores.get(eid, 0.0) + weight
        lst = matched_kw.setdefault(eid, [])
        if kw not in lst:
            lst.append(kw)

    for kw in keywords:
        pat = f"%{kw.replace('%', '').replace('_', '')}%"
        # 1) 标题 / 简介命中
        w_rows = conn.execute(
            "SELECT DISTINCT entity_id, "
            "  CASE WHEN lower(COALESCE(title,'')) LIKE lower(?) "
            "         OR lower(COALESCE(title_original,'')) LIKE lower(?) THEN 3.0 ELSE 1.5 END AS wt "
            "FROM works "
            "WHERE purity_status='keep' AND entity_id IS NOT NULL "
            "  AND (lower(COALESCE(title,'')) LIKE lower(?) "
            "       OR lower(COALESCE(title_original,'')) LIKE lower(?) "
            "       OR lower(COALESCE(description,'')) LIKE lower(?)) "
            "LIMIT 120",
            (pat, pat, pat, pat, pat),
        ).fetchall()
        for r in w_rows:
            _add(str(r["entity_id"]), float(r["wt"]), kw)

        # 2) 标签命中
        t_rows = conn.execute(
            "SELECT DISTINCT w.entity_id FROM work_tags t "
            "JOIN works w ON w.id = t.work_id "
            "WHERE w.purity_status='keep' AND w.entity_id IS NOT NULL "
            "  AND (lower(t.normalized_tag) LIKE lower(?) OR lower(t.tag) LIKE lower(?)) "
            "LIMIT 120",
            (pat, pat),
        ).fetchall()
        for r in t_rows:
            _add(str(r["entity_id"]), 2.0, kw)

        # 3) 角色名/简介命中
        c_rows = conn.execute(
            "SELECT DISTINCT c.entity_id FROM characters c "
            "JOIN works w ON w.id = c.work_id "
            "WHERE w.purity_status='keep' AND c.entity_id IS NOT NULL "
            "  AND (lower(COALESCE(c.name,'')) LIKE lower(?) "
            "       OR lower(COALESCE(c.description,'')) LIKE lower(?)) "
            "LIMIT 80",
            (pat, pat),
        ).fetchall()
        for r in c_rows:
            _add(str(r["entity_id"]), 1.2, kw)

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    return {eid: (sc, matched_kw.get(eid, [])) for eid, sc in ranked}


def _score_keywords_on_candidates(
    conn: sqlite3.Connection,
    candidate_eids: list[str],
    keywords: list[str],
) -> dict[str, tuple[float, list[str]]]:
    """仅对向量召回的少量候选实体做内存关键词加权（< 5ms，零全表扫描）。"""
    if not candidate_eids or not keywords:
        return {}
    ph = ",".join("?" * len(candidate_eids))
    text_by_ent: dict[str, str] = {}
    for r in conn.execute(
        f"SELECT entity_id, primary_title, title_zh, title_orig, brief_summary "
        f"FROM entities WHERE entity_id IN ({ph})",
        candidate_eids,
    ).fetchall():
        eid = str(r["entity_id"])
        text_by_ent[eid] = " ".join(
            str(r[k] or "") for k in ("primary_title", "title_zh", "title_orig", "brief_summary")
        ).lower()

    for r in conn.execute(
        f"SELECT w.entity_id, t.normalized_tag FROM work_tags t "
        f"JOIN works w ON w.id = t.work_id WHERE w.entity_id IN ({ph})",
        candidate_eids,
    ).fetchall():
        eid = str(r["entity_id"])
        text_by_ent[eid] = text_by_ent.get(eid, "") + " " + str(r["normalized_tag"]).lower()

    out: dict[str, tuple[float, list[str]]] = {}
    for eid in candidate_eids:
        hay = text_by_ent.get(eid, "")
        if not hay:
            continue
        matched = [kw for kw in keywords if kw.lower() in hay]
        if matched:
            out[eid] = (float(len(matched)), matched)
    return out


def fuzzy_find_works(
    conn: sqlite3.Connection,
    *,
    description: str,
    vector_index: FuzzyVectorIndex | None = None,
    query_vector: list[float] | None = None,
    media_type: str | None = None,
    region: str | None = None,
    yuri_confidence: list[str] | str | None = None,
    exclude_tags: list[str] | None = None,
    year_min: int | None = None,
    year_max: int | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """根据模糊剧情/人设/片段描述执行 RRF 双路混合召回（向量 + 关键词）。"""
    limit = clamp_int(limit, 8, 1, 15)
    cleaned = (description or "").strip()
    if not cleaned:
        return {"mode": "empty", "total": 0, "items": []}

    allowed = _allowed_entities_from_sql(
        conn,
        media_type=media_type,
        region=region,
        yuri_confidence=yuri_confidence,
        exclude_tags=exclude_tags,
        year_min=year_min,
        year_max=year_max,
    )
    if not allowed:
        return {"mode": "filtered_empty", "total": 0, "items": []}

    vec_hits: list[tuple[str, float]] = []
    if vector_index is not None and query_vector:
        vec_hits = vector_index.search_vector(query_vector, allowed_entity_ids=allowed, top_k=40)

    keywords = extract_fuzzy_keywords(cleaned, max_terms=10, use_jieba=False)
    if vec_hits:
        # 树莓派轻量化路径：向量已召回 Top 40，仅在候选子集内做轻量关键词匹配，避免全表 LIKE 扫描
        cand_eids = [eid for eid, _ in vec_hits]
        kw_map = _score_keywords_on_candidates(conn, cand_eids, keywords)
    else:
        kw_map = _keyword_fuzzy_recall(conn, keywords, allowed, top_k=25)
    kw_ranked = sorted(kw_map.items(), key=lambda kv: (-kv[1][0], kv[0]))

    # RRF 融合（向量路权重 1.4，关键词路权重 1.0）
    rrf_k = 60.0
    rrf_scores: dict[str, float] = {}
    vec_sim_map: dict[str, float] = {}
    for rank, (eid, sim) in enumerate(vec_hits, 1):
        vec_sim_map[eid] = sim
        rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.4 / (rrf_k + rank)
    for rank, (eid, _) in enumerate(kw_ranked, 1):
        rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.0 / (rrf_k + rank)

    if not rrf_scores:
        return {
            "mode": "hybrid" if vec_hits else "keyword_only",
            "keywords": keywords,
            "total": 0,
            "items": [],
        }

    top_eids = [
        eid
        for eid, _ in sorted(
            rrf_scores.items(),
            key=lambda kv: (-kv[1], -vec_sim_map.get(kv[0], 0.0), kv[0]),
        )[:limit]
    ]

    items: list[dict[str, Any]] = []
    for eid in top_eids:
        ent = conn.execute(
            "SELECT entity_id, primary_title, title_zh, title_orig, media_type, region, "
            "year, score, yuri_confidence, brief_summary FROM entities WHERE entity_id = ?",
            (eid,),
        ).fetchone()
        if not ent:
            continue
        member_ids = _entity_member_ids(conn, eid, eid)
        tag_groups = _fetch_tags_for_work_ids(conn, member_ids)
        display_tags = [
            t for t in [*tag_groups["plot"], *tag_groups["general"]]
            if t not in GENERIC_SIMILARITY_TAGS
        ][:6]
        # 优先拿中文简介
        desc = ent["brief_summary"]
        if not desc and member_ids:
            ph = ",".join("?" * len(member_ids))
            r_d = conn.execute(
                f"SELECT description FROM works WHERE id IN ({ph}) AND description IS NOT NULL LIMIT 1",
                member_ids,
            ).fetchone()
            if r_d:
                desc = r_d["description"]
        short_desc, _ = _truncate(desc, 180)

        # 附带最多 4 个主要角色名，方便模型核对人设线索
        char_rows = conn.execute(
            "SELECT name FROM characters WHERE entity_id = ? AND name IS NOT NULL LIMIT 4",
            (eid,),
        ).fetchall()
        main_chars = [str(r["name"]) for r in char_rows]

        items.append({
            "entity_id": eid,
            "title": ent["title_zh"] or ent["primary_title"],
            "title_original": ent["title_orig"],
            "media_type": ent["media_type"],
            "region": ent["region"],
            "year": ent["year"],
            "score": score_to_10(ent["score"]),
            "yuri_confidence": ent["yuri_confidence"],
            "top_tags": display_tags,
            "ending_tags": tag_groups["ending"],
            "spoiler_warnings": _extract_spoiler_warnings(tag_groups["ending"]),
            "short_desc": short_desc,
            "main_characters": main_chars,
            "sources": _entity_sources(conn, eid, None),
            "vector_sim": vec_sim_map.get(eid),
            "matched_keywords": kw_map[eid][1] if eid in kw_map else [],
        })

    return {
        "mode": "hybrid" if vec_hits else "keyword_only",
        "vector_ready": bool(vector_index and vector_index.is_ready),
        "keywords": keywords,
        "total": len(rrf_scores),
        "items": items,
    }
