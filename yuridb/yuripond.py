"""YuriPond（百合池 yuripond.com）29 维度人工精标排雷库：同步、建库、只读管理与高精准筛选。

零额外 pip 依赖（纯 Python 标准库），全量上游静态包仅 ~640 KB，
可在树莓派上 ~0.5 秒完成在线同步与原子热重载。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from yuridb.config import clamp_int
from yuridb.fts import build_fts_match_expr, like_escape, safe_json_loads, split_chars_for_fts
from yuridb.store import YuriStateStore

T = TypeVar("T")

YURIPOND_HOMEPAGE = "https://yuripond.com/"
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; AstrBot-YuriDB/0.4; +https://github.com/inkbarrel/astrbot_plugin_yuridb)"

# 多值数组字段（统一进入 yp_tags 倒排索引）
MULTI_VALUE_DIMS: tuple[str, ...] = (
    "cat", "ply", "plt", "dlc", "end",
    "ori", "rel", "ctr", "el", "vis",
    "drw", "vd", "vl", "vw", "pub",
    "iss", "cty", "mk", "chr", "cv",
)

# 评价等级数值权重（用于排序和“好评以上”筛选）
RATING_RANK: dict[str, int] = {
    "好评如潮": 6,
    "特别好评": 5,
    "好评": 4,
    "多半好评": 3,
    "褒贬不一": 2,
    "多半差评": 1,
    "差评如潮": 0,
}

# 口语别名 → 规范枚举映射
_NAT_ALIASES: dict[str, str] = {
    "爱情": "爱情",
    "真百": "爱情",
    "纯爱": "爱情",
    "恋爱": "爱情",
    "情感羁绊": "情感羁绊",
    "轻百": "情感羁绊",
    "羁绊": "情感羁绊",
    "友情类互动": "友情类互动",
    "友情": "友情类互动",
    "贴贴": "友情类互动",
}

_FEM_ALIASES: dict[str, list[str]] = {
    "全女": ["全女"],
    "纯全女": ["全女"],
    "全女班": ["全女"],
    "主要角色全女": ["主要角色全女"],
    "主角全女": ["主要角色全女"],
    "主全女": ["主要角色全女"],
    "全女或主全女": ["全女", "主要角色全女"],
    "无男主": ["全女", "主要角色全女"],
    "非全女": ["非全女"],
}

_REG_ALIASES: dict[str, str] = {
    "国产": "国产",
    "国gal": "国产",
    "国游": "国产",
    "cn": "国产",
    "中国": "国产",
    "海外": "海外",
    "日游": "海外",
    "国外": "海外",
}

_VOICE_LANG_ALIASES: dict[str, str] = {
    "中配": "普通话配音",
    "国配": "普通话配音",
    "中文配音": "普通话配音",
    "普通话配音": "普通话配音",
    "日配": "日文配音",
    "日语配音": "日文配音",
    "日文配音": "日文配音",
    "英配": "英语配音",
    "英语配音": "英语配音",
    "粤配": "粤语配音",
    "粤语配音": "粤语配音",
    "韩配": "韩文配音",
    "韩文配音": "韩文配音",
}

_VOICE_DENSITY_ALIASES: dict[str, str] = {
    "全配音": "全配音",
    "全语音": "全配音",
    "主要角色配音": "主要角色配音",
    "部分配音": "部分配音",
    "无配音": "无配音",
}

_RATING_GROUPS: dict[str, list[str]] = {
    "好评如潮": ["好评如潮"],
    "特别好评": ["特别好评"],
    "特别好评以上": ["好评如潮", "特别好评"],
    "好评以上": ["好评如潮", "特别好评", "好评"],
    "好评": ["好评"],
    "多半好评": ["多半好评"],
    "多半好评以上": ["好评如潮", "特别好评", "好评", "多半好评"],
}

# 排雷口语词 → (dim, val) 匹配规则（dim=None 表示跨所有相关维度匹配）
_EXCLUDE_ALIASES: dict[str, list[tuple[str | None, str]]] = {
    "ai": [("drw", "应用AI技术"), ("vw", "AI配音")],
    "ai绘画": [("drw", "应用AI技术")],
    "ai画": [("drw", "应用AI技术")],
    "ai作画": [("drw", "应用AI技术")],
    "应用ai技术": [("drw", "应用AI技术")],
    "ai配音": [("vw", "AI配音")],
    "扶她": [("ctr", "扶她"), ("el", "扶她")],
    "futa": [("ctr", "扶她"), ("el", "扶她")],
    "跨性别": [("ctr", "跨性别")],
    "有毒关系": [("ctr", "有毒关系")],
    "abo": [("ctr", "ABO")],
    "ntr": [("rel", "NTR"), ("el", "NTR")],
    "后宫": [("rel", "后宫"), ("el", "后宫")],
    "修罗场": [("rel", "修罗场")],
    "三角": [("rel", "三角关系")],
    "三角关系": [("rel", "三角关系")],
    "骨科": [("rel", "骨科/伪骨")],
    "伪骨": [("rel", "骨科/伪骨")],
    "骨科/伪骨": [("rel", "骨科/伪骨")],
    "母女": [("rel", "母女/养继母女")],
    "师生": [("rel", "师生")],
    "前任": [("rel", "前任"), ("el", "前女友/前妻")],
    "水仙": [("rel", "水仙")],
    "多性向": [("ori", "多性向百合线")],
    "自选性别": [("ori", "自选性别")],
    "非全女": [("__fem__", "非全女")],
    "恐怖": [("el", "心理恐怖"), ("el", "恐怖")],
    "心理恐怖": [("el", "心理恐怖")],
    "暗黑": [("el", "暗黑")],
    "死亡": [("el", "死亡")],
    "be": [("el", "致郁"), ("el", "悲剧"), ("el", "BE")],
}

YURIPOND_DDL = """
CREATE TABLE yp_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
) WITHOUT ROWID;

CREATE TABLE yp_games (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    norm_title      TEXT NOT NULL,
    cover_url       TEXT,
    updated_at      TEXT,
    release_date    TEXT,
    year            INTEGER,
    year_label      TEXT,
    plot_zh         TEXT,
    plot_en         TEXT,
    nat             TEXT,
    fem             TEXT,
    st              TEXT,
    pr              TEXT,
    price_min       INTEGER,
    rt              TEXT,
    rating_rank     INTEGER DEFAULT 0,
    bs              TEXT,
    reg             TEXT,
    cn              TEXT,
    has_controversy INTEGER DEFAULT 0,
    has_ai_art      INTEGER DEFAULT 0,
    has_ai_voice    INTEGER DEFAULT 0,
    raw_json        TEXT
);

CREATE TABLE yp_tags (
    game_id TEXT NOT NULL,
    dim     TEXT NOT NULL,
    val     TEXT NOT NULL
);

CREATE VIRTUAL TABLE yp_games_fts USING fts5(
    title,
    plot,
    tags,
    chars_cvs,
    content='',
    detail='none',
    tokenize='unicode61'
);

CREATE INDEX idx_yp_games_norm_title ON yp_games(norm_title);
CREATE INDEX idx_yp_games_filters ON yp_games(fem, nat, cn, reg, st, rating_rank);
CREATE INDEX idx_yp_tags_dim_val ON yp_tags(dim, val);
CREATE INDEX idx_yp_tags_game_id ON yp_tags(game_id);
"""


class YuriPondNotReadyError(RuntimeError):
    """YuriPond 本地库尚未同步或不可读时抛出。"""


def normalize_match_title(raw: str | None) -> str:
    """将游戏标题归一化用于跨库精确标题对齐（去中英标点与空白、转小写）。"""
    if not raw:
        return ""
    s = raw.strip().lower()
    s = re.sub(r"[\s《》「」『』【】\[\]()（）:：\-—_~～!！?？·・.,，。'\"`]+", "", s)
    return s


def _parse_year(year_label: str | None, release_date: str | None) -> int | None:
    for cand in (year_label, release_date):
        if not cand:
            continue
        m = re.search(r"(\d{4})", str(cand))
        if m:
            yr = int(m.group(1))
            if 1980 <= yr <= 2035:
                return yr
    return None


def _parse_price_min(pr: str | None) -> int | None:
    if not pr:
        return None
    s = str(pr).strip()
    if s == "免费":
        return 0
    if "10以下" in s:
        return 1
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else None


def parse_games_data_js(js_text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """安全解析 yuripond.com 的 `pages/games-data.<hash>.js`（不执行 JS）。"""
    decoder = json.JSONDecoder()

    meta: dict[str, Any] = {}
    m_meta = re.search(r"var\s+GAMES_META\s*=\s*", js_text)
    if m_meta:
        meta_obj, _ = decoder.raw_decode(js_text, m_meta.end())
        if isinstance(meta_obj, dict):
            meta = meta_obj

    m_games = re.search(r"var\s+(?:GAMES|GAMES_DATA)\s*=\s*", js_text)
    if not m_games:
        raise ValueError("未在 games-data JS 中找到 GAMES 数组定义")
    games_obj, _ = decoder.raw_decode(js_text, m_games.end())
    if not isinstance(games_obj, list):
        raise ValueError("GAMES 数据格式无效（预期为 JSON 数组）")

    return meta, [g for g in games_obj if isinstance(g, dict)]


def fetch_yuripond_payload(
    homepage_url: str = YURIPOND_HOMEPAGE,
    timeout: int = 25,
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """从 yuripond.com 在线拉取最新静态数据包（约 640 KB）。"""
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    req_home = urllib.request.Request(homepage_url, headers=headers)
    with urllib.request.urlopen(req_home, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    m_js = re.search(r'["\']([^"\']*games-data[^"\']*\.js)["\']', html)
    if not m_js:
        raise ValueError("未在 yuripond.com 首页找到 games-data.*.js 引用")

    data_url = urllib.parse.urljoin(homepage_url, m_js.group(1))
    req_js = urllib.request.Request(data_url, headers=headers)
    with urllib.request.urlopen(req_js, timeout=timeout) as resp:
        js_text = resp.read().decode("utf-8", errors="replace")

    meta, games = parse_games_data_js(js_text)
    return meta, games, data_url


def build_yuripond_sqlite(
    output_path: str | Path,
    meta: dict[str, Any],
    games: list[dict[str, Any]],
    *,
    data_url: str = "",
) -> dict[str, Any]:
    """原子构建轻量只读友好的 `yuripond.sqlite`。"""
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
        conn.executescript(YURIPOND_DDL)
        cur = conn.cursor()

        tag_count = 0
        char_count = 0
        cv_count = 0
        for g in games:
            gid = str(g.get("id") or "").strip()
            title = str(g.get("n") or "").strip()
            if not gid or not title:
                continue

            yr_label = str(g.get("yr") or "").strip() or None
            rd = str(g.get("rd") or "").strip() or None
            year = _parse_year(yr_label, rd)
            pr = str(g.get("pr") or "").strip() or None
            rt = str(g.get("rt") or "").strip() or None
            ctr_list = [str(x).strip() for x in (g.get("ctr") or []) if str(x or "").strip()]
            drw_list = [str(x).strip() for x in (g.get("drw") or []) if str(x or "").strip()]
            vw_list = [str(x).strip() for x in (g.get("vw") or []) if str(x or "").strip()]

            has_controversy = 1 if any(c not in {"未标注争议", "待确认"} for c in ctr_list) else 0
            has_ai_art = 1 if "应用AI技术" in drw_list else 0
            has_ai_voice = 1 if "AI配音" in vw_list else 0

            plot_zh = str(g.get("pl") or "").strip() or None
            plot_en = str(g.get("plEn") or "").strip() or None

            cur.execute(
                """
                INSERT INTO yp_games(
                    id, title, norm_title, cover_url, updated_at, release_date,
                    year, year_label, plot_zh, plot_en, nat, fem, st, pr, price_min,
                    rt, rating_rank, bs, reg, cn,
                    has_controversy, has_ai_art, has_ai_voice, raw_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    gid,
                    title,
                    normalize_match_title(title),
                    str(g.get("c") or "").strip() or None,
                    str(g.get("t") or "").strip() or None,
                    rd,
                    year,
                    yr_label,
                    plot_zh,
                    plot_en,
                    str(g.get("nat") or "").strip() or None,
                    str(g.get("fem") or "").strip() or None,
                    str(g.get("st") or "").strip() or None,
                    pr,
                    _parse_price_min(pr),
                    rt,
                    RATING_RANK.get(rt or "", 0),
                    str(g.get("bs") or "").strip() or None,
                    str(g.get("reg") or "").strip() or None,
                    str(g.get("cn") or "").strip() or None,
                    has_controversy,
                    has_ai_art,
                    has_ai_voice,
                    json.dumps(g, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            rowid = cur.lastrowid

            tag_rows: list[tuple[str, str, str]] = []
            fts_tags: list[str] = []
            fts_chars_cvs: list[str] = []
            # 将完整标题与按 '|' 拆分后的中/英子标题归一化入索引，支持“中文名|English”精准跨库对齐
            norm_title_segs = {normalize_match_title(title)}
            if "|" in title:
                for seg in title.split("|"):
                    ns = normalize_match_title(seg)
                    if ns:
                        norm_title_segs.add(ns)
            for ns in norm_title_segs:
                if ns:
                    tag_rows.append((gid, "title_norm", ns))
            for dim in MULTI_VALUE_DIMS:
                vals = g.get(dim)
                if not isinstance(vals, list):
                    continue
                seen_v: set[str] = set()
                for v in vals:
                    sv = str(v or "").strip()
                    if not sv or sv in seen_v:
                        continue
                    seen_v.add(sv)
                    tag_rows.append((gid, dim, sv))
                    if dim in {"chr", "cv"}:
                        fts_chars_cvs.append(sv)
                        if dim == "chr":
                            char_count += 1
                        else:
                            cv_count += 1
                    elif dim in {"cat", "ply", "rel", "ctr", "el", "mk", "pub", "plt", "end", "ori"}:
                        fts_tags.append(sv)

            if tag_rows:
                cur.executemany("INSERT INTO yp_tags(game_id, dim, val) VALUES (?,?,?)", tag_rows)
                tag_count += len(tag_rows)

            cur.execute(
                "INSERT INTO yp_games_fts(rowid, title, plot, tags, chars_cvs) VALUES (?,?,?,?,?)",
                (
                    rowid,
                    split_chars_for_fts(title),
                    split_chars_for_fts(" ".join(x for x in (plot_zh, plot_en) if x)),
                    split_chars_for_fts(" ".join(fts_tags)),
                    split_chars_for_fts(" ".join(fts_chars_cvs)),
                ),
            )

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta_rows = [
            ("source", str(meta.get("source") or "")),
            ("total", str(len(games))),
            ("synced_at", now_iso),
            ("data_url", data_url),
            ("fields_count", str(len(meta.get("fields") or []))),
        ]
        cur.executemany("INSERT INTO yp_meta(key, value) VALUES (?,?)", meta_rows)
        conn.commit()
        conn.execute("INSERT INTO yp_games_fts(yp_games_fts) VALUES ('optimize')")
        conn.execute("ANALYZE")
        conn.commit()
        cur.close()
    finally:
        conn.close()

    for _attempt in range(5):
        try:
            os.replace(tmp, out)
            break
        except PermissionError:
            if _attempt == 4:
                raise
            time.sleep(0.15)
    size_bytes = out.stat().st_size
    return {
        "path": str(out),
        "games": len(games),
        "tags": tag_count,
        "characters": char_count,
        "cvs": cv_count,
        "source": str(meta.get("source") or ""),
        "data_url": data_url,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
    }


def sync_yuripond_online(
    output_path: str | Path,
    *,
    homepage_url: str = YURIPOND_HOMEPAGE,
    timeout: int = 25,
) -> dict[str, Any]:
    """一键从 yuripond.com 拉取最新 640 KB 数据并原子重建 yuripond.sqlite。"""
    t0 = time.perf_counter()
    meta, games, data_url = fetch_yuripond_payload(homepage_url=homepage_url, timeout=timeout)
    stats = build_yuripond_sqlite(output_path, meta, games, data_url=data_url)
    stats["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return stats


class YuriPondManager:
    """线程安全的只读 YuriPond SQLite 管理器，支持原子热重载。"""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._lock = threading.RLock()
        self._ready = False
        self._last_error: str | None = None
        self._file_size_bytes: int = 0

    @property
    def db_path(self) -> Path:
        with self._lock:
            return self._path

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._ready

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def file_size_bytes(self) -> int:
        with self._lock:
            return self._file_size_bytes

    def load(self) -> bool:
        ok, _ = self.reload()
        return ok

    def reload(self, new_path: str | Path | None = None) -> tuple[bool, str]:
        with self._lock:
            if new_path is not None:
                self._path = Path(new_path)
            if not self._path.exists() or not self._path.is_file():
                self._ready = False
                self._file_size_bytes = 0
                self._last_error = f"未找到 yuripond.sqlite（{self._path}），可在 WebUI 或用 /yuri 同步百合池 拉取"
                return False, self._last_error
            try:
                conn = self._open_ro_unlocked()
                try:
                    tbls = {
                        str(r[0])
                        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    required = {"yp_meta", "yp_games", "yp_tags", "yp_games_fts"}
                    missing = required - tbls
                    if missing:
                        raise ValueError(f"缺少必要表：{', '.join(sorted(missing))}")
                    cnt = int(conn.execute("SELECT COUNT(*) FROM yp_games").fetchone()[0])
                    src_row = conn.execute("SELECT value FROM yp_meta WHERE key = 'source'").fetchone()
                    src_ver = str(src_row[0]) if src_row else ""
                finally:
                    conn.close()
                self._file_size_bytes = self._path.stat().st_size
                self._ready = True
                self._last_error = None
                size_mb = self._file_size_bytes / (1024 * 1024)
                ver_part = f"，版本 {src_ver}" if src_ver else ""
                return True, f"已加载 YuriPond 百合池 {cnt} 部精标游戏（{size_mb:.2f} MB{ver_part}）"
            except Exception as exc:
                self._ready = False
                self._last_error = f"YuriPond 库校验失败：{exc}"
                return False, self._last_error

    def _open_ro_unlocked(self) -> sqlite3.Connection:
        uri = f"{self._path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
        return conn

    def run_read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        with self._lock:
            if not self._ready:
                raise YuriPondNotReadyError(self._last_error or "YuriPond 百合池数据库尚未就绪")
            conn = self._open_ro_unlocked()
        try:
            return fn(conn)
        finally:
            conn.close()


def _format_game_card(row: sqlite3.Row, raw: dict[str, Any]) -> dict[str, Any]:
    """将数据库行与 raw_json 转为紧凑、高可读的排雷卡片。"""
    ctr = [c for c in (raw.get("ctr") or []) if c not in {"未标注争议", "待确认"}]
    drw = list(raw.get("drw") or [])
    vw = list(raw.get("vw") or [])
    warnings: list[str] = []
    if ctr:
        warnings.append("争议设定：" + "、".join(ctr))
    if "应用AI技术" in drw:
        warnings.append("含AI绘画")
    if "AI配音" in vw:
        warnings.append("含AI配音")
    rels = list(raw.get("rel") or [])
    sensitive_rel_set = {"NTR", "后宫", "修罗场", "三角关系", "骨科/伪骨", "母女/养继母女", "师生", "前任"}
    sensitive_rels = [r for r in rels if r in sensitive_rel_set]
    if sensitive_rels:
        warnings.append("关系提示：" + "、".join(sensitive_rels))

    vl = [x for x in (raw.get("vl") or []) if x not in {"无配音", "待确认"}]
    vd = [x for x in (raw.get("vd") or []) if x not in {"无配音", "待确认"}]
    voice_info = " / ".join([*vd, *vl]) if (vd or vl) else "无配音"

    plot = str(row["plot_zh"] or row["plot_en"] or "").strip()
    if len(plot) > 140:
        plot = plot[:140].rstrip() + "...[截断]"

    return {
        "yuripond_id": str(row["id"]),
        "title": str(row["title"]),
        "year": row["year"],
        "year_label": row["year_label"],
        "release_date": row["release_date"],
        "release_status": row["st"],
        "yuri_nature": row["nat"],
        "female_ratio": row["fem"],
        "orientation": list(raw.get("ori") or []),
        "has_chinese": row["cn"],
        "region": row["reg"],
        "countries": list(raw.get("cty") or []),
        "rating": row["rt"],
        "price": row["pr"],
        "categories": list(raw.get("cat") or []),
        "gameplay": list(raw.get("ply") or [])[:4],
        "platforms": list(raw.get("plt") or [])[:4],
        "ending_structure": list(raw.get("end") or []),
        "relationships": rels,
        "controversies": ctr,
        "ai_art": bool(row["has_ai_art"]),
        "ai_voice": bool(row["has_ai_voice"]),
        "voice_info": voice_info,
        "elements": list(raw.get("el") or [])[:8],
        "makers": list(raw.get("mk") or [])[:4],
        "characters": list(raw.get("chr") or [])[:6],
        "cvs": list(raw.get("cv") or [])[:6],
        "warnings": warnings,
        "plot": plot or None,
        "url": f"https://yuripond.com/game/{row['id']}/",
    }


def _fts_yuripond_candidates(conn: sqlite3.Connection, query: str) -> dict[int, int]:
    """FTS5 + LIKE 兜底，返回 rowid -> match_tier (0=精确/前缀标题, 1=标题包含, 2=全文/角色/CV/标签)。"""
    cleaned = (query or "").strip()
    if not cleaned:
        return {}
    tiers: dict[int, int] = {}
    q_low = cleaned.lower()
    like_pat = f"%{like_escape(cleaned)}%"

    # 1) 标题直接匹配（最快且精确）
    for r in conn.execute(
        "SELECT rowid, title FROM yp_games WHERE title LIKE ? ESCAPE '\\'",
        (like_pat,),
    ).fetchall():
        t_low = str(r["title"] or "").lower()
        tiers[int(r["rowid"])] = 0 if (t_low == q_low or t_low.startswith(q_low)) else 1

    # 2) FTS5 匹配（标题/简介/标签/角色/CV）
    expr = build_fts_match_expr(cleaned)
    if expr:
        try:
            for r in conn.execute(
                "SELECT rowid FROM yp_games_fts WHERE yp_games_fts MATCH ? LIMIT 200",
                (expr,),
            ).fetchall():
                rid = int(r["rowid"])
                tiers.setdefault(rid, 2)
        except sqlite3.OperationalError:
            pass

    # 3) 倒排标签/角色/CV 精确兜底
    for r in conn.execute(
        """
        SELECT DISTINCT g.rowid
        FROM yp_tags t JOIN yp_games g ON g.id = t.game_id
        WHERE t.val LIKE ? ESCAPE '\\'
        LIMIT 120
        """,
        (like_pat,),
    ).fetchall():
        tiers.setdefault(int(r["rowid"]), 2)

    return tiers


def _to_str_list(val: list[str] | str | None) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        parts = re.split(r"[,，、]+", val)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if str(x or "").strip()]
    s = str(val).strip()
    return [s] if s else []


def filter_yuripond_games(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    yuri_nature: list[str] | str | None = None,
    female_ratio: list[str] | str | None = None,
    has_chinese: bool | str | None = None,
    region: list[str] | str | None = None,
    category: list[str] | str | None = None,
    platform: list[str] | str | None = None,
    release_status: list[str] | str | None = None,
    rating: list[str] | str | None = None,
    free_only: bool = False,
    voice_lang: list[str] | str | None = None,
    voice_density: list[str] | str | None = None,
    tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    match_all_tags: bool = True,
    exclude_controversial: bool = False,
    exclude_ai: bool = False,
    year_min: int | None = None,
    year_max: int | None = None,
    sort_by: str = "rating",
    limit: int = 8,
    store: YuriStateStore | None = None,
) -> dict[str, Any]:
    """按 YuriPond 29 维度人工精标属性执行精确集合筛选与严格排雷。"""
    limit = clamp_int(limit, 8, 1, 20)
    sort_key = sort_by if sort_by in {"rating", "year", "updated", "relevance"} else "rating"

    cleaned_q = (query or "").strip()
    if cleaned_q and store is not None:
        cleaned_q = store.resolve_title_alias(cleaned_q)

    clauses: list[str] = []
    params: list[Any] = []

    raw_nats = _to_str_list(yuri_nature)
    if raw_nats:
        nats = list(dict.fromkeys(_NAT_ALIASES.get(x.lower(), x) for x in raw_nats))
        ph = ",".join("?" * len(nats))
        clauses.append(f"g.nat IN ({ph})")
        params.extend(nats)

    raw_fems = _to_str_list(female_ratio)
    if raw_fems:
        expanded_fems: list[str] = []
        for s in raw_fems:
            for m in _FEM_ALIASES.get(s.lower(), [s]):
                if m not in expanded_fems:
                    expanded_fems.append(m)
        if expanded_fems:
            ph = ",".join("?" * len(expanded_fems))
            clauses.append(f"g.fem IN ({ph})")
            params.extend(expanded_fems)

    if has_chinese is not None and has_chinese != "":
        if isinstance(has_chinese, bool):
            cn_val = "有" if has_chinese else "无"
        else:
            low = str(has_chinese).strip().lower()
            cn_val = "有" if low in {"有", "true", "1", "yes", "官中", "中文"} else "无"
        clauses.append("g.cn = ?")
        params.append(cn_val)

    raw_regs = _to_str_list(region)
    if raw_regs:
        regs = list(dict.fromkeys(_REG_ALIASES.get(x.lower(), x) for x in raw_regs))
        ph = ",".join("?" * len(regs))
        clauses.append(f"g.reg IN ({ph})")
        params.extend(regs)

    raw_sts = _to_str_list(release_status)
    if raw_sts:
        norm_sts: list[str] = []
        for st_s in raw_sts:
            if st_s in {"已发售", "发售"}:
                val = "已发售"
            elif st_s.lower() in {"demo", "试玩", "完成demo"}:
                val = "完成Demo"
            elif st_s in {"商品页", "完成商品页", "商店页"}:
                val = "完成商品页"
            else:
                val = st_s
            if val not in norm_sts:
                norm_sts.append(val)
        ph = ",".join("?" * len(norm_sts))
        clauses.append(f"g.st IN ({ph})")
        params.extend(norm_sts)

    if free_only:
        clauses.append("g.pr = '免费'")

    raw_rts = _to_str_list(rating)
    if raw_rts:
        expanded_rts: list[str] = []
        for s in raw_rts:
            for m in _RATING_GROUPS.get(s, [s]):
                if m not in expanded_rts:
                    expanded_rts.append(m)
        if expanded_rts:
            ph = ",".join("?" * len(expanded_rts))
            clauses.append(f"g.rt IN ({ph})")
            params.extend(expanded_rts)

    raw_cats = _to_str_list(category)
    if raw_cats:
        ph = ",".join("?" * len(raw_cats))
        clauses.append(
            f"EXISTS (SELECT 1 FROM yp_tags t WHERE t.game_id = g.id AND t.dim = 'cat' AND lower(t.val) IN ({ph}))"
        )
        params.extend([c.lower() for c in raw_cats])

    raw_plts = _to_str_list(platform)
    if raw_plts:
        plt_or = " OR ".join("lower(t.val) LIKE lower(?)" for _ in raw_plts)
        clauses.append(f"EXISTS (SELECT 1 FROM yp_tags t WHERE t.game_id = g.id AND t.dim = 'plt' AND ({plt_or}))")
        params.extend([f"%{p}%" for p in raw_plts])

    raw_vls = _to_str_list(voice_lang)
    if raw_vls:
        vls = list(dict.fromkeys(_VOICE_LANG_ALIASES.get(x.lower(), x) for x in raw_vls))
        ph = ",".join("?" * len(vls))
        clauses.append(f"EXISTS (SELECT 1 FROM yp_tags t WHERE t.game_id = g.id AND t.dim = 'vl' AND t.val IN ({ph}))")
        params.extend(vls)

    raw_vds = _to_str_list(voice_density)
    if raw_vds:
        vds = list(dict.fromkeys(_VOICE_DENSITY_ALIASES.get(x.lower(), x) for x in raw_vds))
        ph = ",".join("?" * len(vds))
        clauses.append(f"EXISTS (SELECT 1 FROM yp_tags t WHERE t.game_id = g.id AND t.dim = 'vd' AND t.val IN ({ph}))")
        params.extend(vds)

    if exclude_controversial:
        clauses.append("g.has_controversy = 0")

    if exclude_ai:
        clauses.append("g.has_ai_art = 0 AND g.has_ai_voice = 0")

    if year_min is not None:
        clauses.append("g.year IS NOT NULL AND g.year >= ?")
        params.append(int(year_min))
    if year_max is not None:
        clauses.append("g.year IS NOT NULL AND g.year <= ?")
        params.append(int(year_max))

    # 包含标签（跨 el / rel / ply / end / cat / mk / ori 匹配）
    clean_tags = [str(t).strip() for t in (tags or []) if str(t or "").strip()]
    if clean_tags:
        sub_clauses: list[str] = []
        sub_params: list[Any] = []
        for rt_tag in clean_tags:
            sub_clauses.append(
                "EXISTS (SELECT 1 FROM yp_tags t WHERE t.game_id = g.id "
                "AND t.dim IN ('el','rel','ply','end','cat','mk','ori','plt') "
                "AND lower(t.val) = lower(?))"
            )
            sub_params.append(rt_tag)
        joiner = " AND " if match_all_tags else " OR "
        clauses.append(f"({joiner.join(sub_clauses)})")
        params.extend(sub_params)

    # 严格排雷标签（跨 ctr / rel / el / drw / vw / ori / fem 全维度排除）
    clean_excl = [str(t).strip() for t in (exclude_tags or []) if str(t or "").strip()]
    for ex in clean_excl:
        mapped_rules = _EXCLUDE_ALIASES.get(ex.lower())
        if mapped_rules:
            for dim, val in mapped_rules:
                if dim == "__fem__":
                    clauses.append("COALESCE(g.fem, '') != ?")
                    params.append(val)
                elif dim:
                    clauses.append(
                        "NOT EXISTS (SELECT 1 FROM yp_tags t "
                        "WHERE t.game_id = g.id AND t.dim = ? AND lower(t.val) = lower(?))"
                    )
                    params.extend([dim, val])
        else:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM yp_tags t WHERE t.game_id = g.id "
                "AND t.dim IN ('ctr','rel','el','drw','vw','ori','cat','ply') "
                "AND lower(t.val) = lower(?))"
            )
            params.append(ex)

    where_sql = " AND ".join(clauses) if clauses else "1=1"
    tier_map: dict[int, int] = {}
    if cleaned_q:
        tier_map = _fts_yuripond_candidates(conn, cleaned_q)
        if not tier_map:
            return {"total": 0, "items": []}
        rids = list(tier_map.keys())
        rows: list[sqlite3.Row] = []
        for start in range(0, len(rids), 400):
            batch = rids[start : start + 400]
            ph = ",".join("?" * len(batch))
            rows.extend(
                conn.execute(
                    f"SELECT rowid, * FROM yp_games g WHERE g.rowid IN ({ph}) AND {where_sql}",
                    [*batch, *params],
                ).fetchall()
            )
    else:
        rows = conn.execute(f"SELECT rowid, * FROM yp_games g WHERE {where_sql}", params).fetchall()

    def _sort_tuple(row: sqlite3.Row) -> tuple[Any, ...]:
        tier = tier_map.get(int(row["rowid"]), 99)
        rr = int(row["rating_rank"] or 0)
        yr = int(row["year"] or 0)
        yr_label = str(row["year_label"] or "").strip()
        rd = str(row["release_date"] or "").strip()
        upd = str(row["updated_at"] or "")
        upd_num = int(upd.replace("-", "")) if upd.replace("-", "").isdigit() else 0
        # 远期估算饼（如 2027E 或占位日期 2030-12-31）排在已明确年份/近期定档作品之后
        is_far_estimate = 1 if (yr_label.upper().endswith("E") or rd >= "2029-01-01") else 0
        st_prio = 0 if row["st"] == "已发售" else 1
        if sort_key == "year":
            return (is_far_estimate, -yr, -upd_num, -rr, st_prio, str(row["id"]))
        if sort_key == "updated":
            return (-upd_num, is_far_estimate, -rr, str(row["id"]))
        if sort_key == "relevance" and cleaned_q:
            return (tier, -rr, st_prio, is_far_estimate, -yr, str(row["id"]))
        # default: rating
        if cleaned_q:
            return (tier, -rr, st_prio, is_far_estimate, -yr, str(row["id"]))
        return (-rr, st_prio, is_far_estimate, -yr, str(row["id"]))

    rows.sort(key=_sort_tuple)
    total = len(rows)
    items: list[dict[str, Any]] = []
    for r in rows[:limit]:
        raw = safe_json_loads(r["raw_json"], {})
        items.append(_format_game_card(r, raw if isinstance(raw, dict) else {}))
    return {"total": total, "items": items}


def find_yuripond_for_titles(
    conn: sqlite3.Connection,
    titles: list[str | None],
) -> dict[str, Any] | None:
    """根据作品中/日/英文标题列表精确匹配 YuriPond 精标排雷卡片（支持“中文|English”双语分段）。"""
    norms: list[str] = []
    for raw_t in titles:
        if not raw_t:
            continue
        for seg in (str(raw_t), *str(raw_t).split("|")):
            nt = normalize_match_title(seg)
            if nt and nt not in norms:
                norms.append(nt)
    if not norms:
        return None
    ph = ",".join("?" * len(norms))
    row = conn.execute(
        f"SELECT * FROM yp_games WHERE norm_title IN ({ph}) ORDER BY rating_rank DESC LIMIT 1",
        norms,
    ).fetchone()
    if row is None:
        row = conn.execute(
            f"""
            SELECT g.* FROM yp_games g
            JOIN yp_tags t ON t.game_id = g.id
            WHERE t.dim = 'title_norm' AND t.val IN ({ph})
            ORDER BY g.rating_rank DESC
            LIMIT 1
            """,
            norms,
        ).fetchone()
    if row is None:
        return None
    raw = safe_json_loads(row["raw_json"], {})
    return _format_game_card(row, raw if isinstance(raw, dict) else {})


def search_yuripond_characters(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    cv: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """按角色名或 CV 检索 YuriPond 的中文角色与中/日 CV 关联记录。"""
    limit = clamp_int(limit, 10, 1, 30)
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    if cv and cv.strip():
        pat = f"%{like_escape(cv.strip())}%"
        rows = conn.execute(
            """
            SELECT t.val AS cv_name, g.id AS game_id, g.title AS game_title, g.year
            FROM yp_tags t JOIN yp_games g ON g.id = t.game_id
            WHERE t.dim = 'cv' AND t.val LIKE ? ESCAPE '\\'
            ORDER BY g.rating_rank DESC, g.year DESC
            LIMIT ?
            """,
            (pat, limit),
        ).fetchall()
        for r in rows:
            key = (str(r["cv_name"]), str(r["game_id"]))
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "id": f"yuripond:{r['game_id']}::cv",
                "name": str(r["cv_name"]),
                "original": None,
                "role": "CV(百合池)",
                "cv": str(r["cv_name"]),
                "birthday": None,
                "explicitness": None,
                "mutuality": None,
                "work_id": f"yuripond:{r['game_id']}",
                "entity_id": None,
                "work_title": str(r["game_title"]),
                "work_media_type": "vn",
                "work_year": r["year"],
            })
        return results

    q = (query or "").strip()
    if not q:
        return []
    pat = f"%{like_escape(q)}%"
    rows = conn.execute(
        """
        SELECT t.dim, t.val, g.id AS game_id, g.title AS game_title, g.year
        FROM yp_tags t JOIN yp_games g ON g.id = t.game_id
        WHERE t.dim IN ('chr', 'cv') AND t.val LIKE ? ESCAPE '\\'
        ORDER BY CASE t.dim WHEN 'chr' THEN 0 ELSE 1 END, g.rating_rank DESC, g.year DESC
        LIMIT ?
        """,
        (pat, limit),
    ).fetchall()
    for r in rows:
        key = (str(r["val"]), str(r["game_id"]))
        if key in seen:
            continue
        seen.add(key)
        is_cv = r["dim"] == "cv"
        results.append({
            "id": f"yuripond:{r['game_id']}::{r['dim']}",
            "name": str(r["val"]),
            "original": None,
            "role": "CV(百合池)" if is_cv else "角色(百合池)",
            "cv": str(r["val"]) if is_cv else None,
            "birthday": None,
            "explicitness": None,
            "mutuality": None,
            "work_id": f"yuripond:{r['game_id']}",
            "entity_id": None,
            "work_title": str(r["game_title"]),
            "work_media_type": "vn",
            "work_year": r["year"],
        })
    return results


def get_yuripond_stats(
    conn: sqlite3.Connection,
    db_path: Path | None = None,
    file_size_bytes: int = 0,
) -> dict[str, Any]:
    meta = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key, value FROM yp_meta").fetchall()}
    total = int(conn.execute("SELECT COUNT(*) FROM yp_games").fetchone()[0])
    cn_cnt = int(conn.execute("SELECT COUNT(*) FROM yp_games WHERE cn = '有'").fetchone()[0])
    dom_cnt = int(conn.execute("SELECT COUNT(*) FROM yp_games WHERE reg = '国产'").fetchone()[0])
    all_fem = int(conn.execute("SELECT COUNT(*) FROM yp_games WHERE fem = '全女'").fetchone()[0])
    main_fem = int(conn.execute("SELECT COUNT(*) FROM yp_games WHERE fem = '主要角色全女'").fetchone()[0])
    ctr_cnt = int(conn.execute("SELECT COUNT(*) FROM yp_games WHERE has_controversy = 1").fetchone()[0])
    ai_cnt = int(conn.execute("SELECT COUNT(*) FROM yp_games WHERE has_ai_art = 1 OR has_ai_voice = 1").fetchone()[0])
    chr_cnt = int(conn.execute("SELECT COUNT(DISTINCT val) FROM yp_tags WHERE dim = 'chr'").fetchone()[0])
    cv_cnt = int(conn.execute("SELECT COUNT(DISTINCT val) FROM yp_tags WHERE dim = 'cv'").fetchone()[0])

    return {
        "ready": True,
        "db_path": str(db_path) if db_path else None,
        "file_size_mb": round(file_size_bytes / (1024 * 1024), 2) if file_size_bytes else 0.0,
        "source": meta.get("source") or "",
        "synced_at": meta.get("synced_at") or "",
        "counts": {
            "games": total,
            "has_chinese": cn_cnt,
            "domestic": dom_cnt,
            "all_female": all_fem,
            "main_female": main_fem,
            "controversial": ctr_cnt,
            "ai_tagged": ai_cnt,
            "unique_characters": chr_cnt,
            "unique_cvs": cv_cnt,
        },
    }


def parse_yuripond_command_args(raw_args: str) -> dict[str, Any]:
    """解析群聊快捷指令 `/yuri 游 <条件...>`。

    示例：
      /yuri 游 全女 官中 免费 好评如潮 -AI -NTR
      /yuri 游 国产 悬疑 全配音 无争议 2023+
    """
    tokens = [t.strip() for t in re.split(r"\s+", (raw_args or "").strip()) if t.strip()]
    query_words: list[str] = []
    tags: list[str] = []
    exclude_tags: list[str] = []
    yuri_nature: str | None = None
    female_ratio: list[str] | None = None
    has_chinese: bool | None = None
    region: str | None = None
    category: str | None = None
    platform: str | None = None
    release_status: str | None = None
    rating: list[str] | None = None
    free_only = False
    voice_lang: str | None = None
    voice_density: str | None = None
    exclude_controversial = False
    exclude_ai = False
    year_min: int | None = None
    year_max: int | None = None
    sort_by = "rating"

    known_cats = {"视觉小说", "角色扮演", "AVG", "互动小说", "动作", "JRPG", "ARPG", "类肉鸽", "经营", "卡牌", "节奏"}
    known_plts = {"steam", "itch", "dlsite", "switch", "ps4", "ps5", "booth"}

    for tok in tokens:
        low = tok.lower()
        if (tok.startswith("-") or tok.startswith("!")) and len(tok) > 1:
            ex = tok[1:].lstrip("#")
            if ex.lower() in {"ai", "ai绘画", "ai配音"}:
                exclude_ai = True
            elif ex in {"争议", "雷", "雷点"}:
                exclude_controversial = True
            else:
                exclude_tags.append(ex)
            continue

        if tok.startswith("#") and len(tok) > 1:
            tags.append(tok[1:])
            continue

        m_yr_range = re.fullmatch(r"(\d{4})-(\d{4})", tok)
        if m_yr_range:
            year_min, year_max = int(m_yr_range.group(1)), int(m_yr_range.group(2))
            continue
        m_yr_min = re.fullmatch(r"(?:>=)?(\d{4})\+?", tok)
        if m_yr_min and (tok.endswith("+") or tok.startswith(">=")):
            year_min = int(m_yr_min.group(1))
            continue

        if tok in {"无争议", "排雷", "无雷"}:
            exclude_controversial = True
            continue
        if low in {"无ai", "不要ai", "非ai"}:
            exclude_ai = True
            continue
        if tok in {"免费", "白嫖"}:
            free_only = True
            continue
        if tok in {"官中", "有官中", "中文"}:
            has_chinese = True
            continue
        if tok in {"无官中", "生肉"}:
            has_chinese = False
            continue
        if tok in {"已发售", "发售"}:
            release_status = "已发售"
            continue
        if low in {"demo", "试玩"}:
            release_status = "完成Demo"
            continue
        if tok in {"最新", "按年份"}:
            sort_by = "year"
            continue
        if tok in {"最近更新", "更新"}:
            sort_by = "updated"
            continue
        if low in _NAT_ALIASES and yuri_nature is None:
            yuri_nature = _NAT_ALIASES[low]
            continue
        if low in _FEM_ALIASES and female_ratio is None:
            female_ratio = list(_FEM_ALIASES[low])
            continue
        if low in _REG_ALIASES and region is None:
            region = _REG_ALIASES[low]
            continue
        if tok in _RATING_GROUPS and rating is None:
            rating = list(_RATING_GROUPS[tok])
            continue
        if low in _VOICE_LANG_ALIASES and voice_lang is None:
            voice_lang = _VOICE_LANG_ALIASES[low]
            continue
        if low in _VOICE_DENSITY_ALIASES and voice_density is None:
            voice_density = _VOICE_DENSITY_ALIASES[low]
            continue
        if tok in known_cats and category is None:
            category = tok
            continue
        if low in known_plts and platform is None:
            platform = tok
            continue

        # 其余短词优先按元素/关系标签（若用户只传一个标题则放 query）
        if len(tokens) == 1:
            query_words.append(tok)
        else:
            tags.append(tok)

    return {
        "query": " ".join(query_words) if query_words else None,
        "yuri_nature": yuri_nature,
        "female_ratio": female_ratio,
        "has_chinese": has_chinese,
        "region": region,
        "category": category,
        "platform": platform,
        "release_status": release_status,
        "rating": rating,
        "free_only": free_only,
        "voice_lang": voice_lang,
        "voice_density": voice_density,
        "tags": tags or None,
        "exclude_tags": exclude_tags or None,
        "exclude_controversial": exclude_controversial,
        "exclude_ai": exclude_ai,
        "year_min": year_min,
        "year_max": year_max,
        "sort_by": sort_by,
    }
