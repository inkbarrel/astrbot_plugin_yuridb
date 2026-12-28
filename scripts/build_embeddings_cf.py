#!/usr/bin/env python3
"""本地 PC 离线为 yuridb.sqlite 构建 float16 模糊寻作向量索引（匹配 CF @cf/baai/bge-m3）。

严禁在树莓派上跑批量建库；在本地 PC 运行完毕后，将生成的：
  - dist/embeddings_fp16.npy   (~14.6 MB, 1024 维 float16 归一化矩阵)
  - dist/embeddings_meta.json  (~0.2 MB, entity_ids 顺序与模型元信息)
上传到树莓派 plugin_data/astrbot_plugin_yuridb/ 或直接通过 WebUI 上传即可。

用法：
  $env:EMBED_API_BASE = "https://api.cloudflare.com/client/v4/accounts/<id>/ai/v1"
  $env:EMBED_API_KEY  = "<token>"
  python scripts/build_embeddings_cf.py --db dist/yuridb.sqlite --model @cf/baai/bge-m3
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yuridb.config import MEDIA_TYPE_LABELS
from yuridb.store import DEFAULT_TITLE_ALIASES

UA = "astrbot-plugin-yuridb-emb-builder/0.3"


def _build_reverse_aliases() -> dict[str, list[str]]:
    rev: dict[str, list[str]] = {}
    for nick, target in DEFAULT_TITLE_ALIASES.items():
        rev.setdefault(target.lower(), []).append(nick)
    return rev


def load_entity_profiles(db_path: Path, max_chars: int = 520) -> list[tuple[str, str]]:
    """为 yuridb.sqlite 中全部 purity_status='keep' 实体拼装富语义检索画像文本。"""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rev_aliases = _build_reverse_aliases()
    try:
        ents = conn.execute(
            "SELECT entity_id, primary_title, title_zh, title_orig, title_en, "
            "media_type, region, year, brief_summary "
            "FROM entities WHERE purity_status='keep' ORDER BY entity_id"
        ).fetchall()

        # 预加载每个实体的标签、简介和主要角色（一次扫描，秒级完成）
        tags_by_ent: dict[str, list[str]] = {}
        for r in conn.execute(
            "SELECT w.entity_id, t.normalized_tag FROM work_tags t "
            "JOIN works w ON w.id = t.work_id "
            "WHERE w.purity_status='keep' AND w.entity_id IS NOT NULL"
        ):
            lst = tags_by_ent.setdefault(str(r["entity_id"]), [])
            tg = str(r["normalized_tag"])
            if tg not in lst and len(lst) < 16:
                lst.append(tg)

        desc_by_ent: dict[str, str] = {}
        for r in conn.execute(
            "SELECT entity_id, description FROM works "
            "WHERE purity_status='keep' AND entity_id IS NOT NULL AND description IS NOT NULL "
            "ORDER BY CASE source WHEN 'bangumi' THEN 0 WHEN 'cngal' THEN 1 "
            "WHEN 'yuri-archive' THEN 2 WHEN 'vndb' THEN 3 ELSE 4 END"
        ):
            eid = str(r["entity_id"])
            if eid not in desc_by_ent and str(r["description"]).strip():
                desc_by_ent[eid] = str(r["description"]).strip()

        chars_by_ent: dict[str, list[str]] = {}
        for r in conn.execute(
            "SELECT entity_id, name, description FROM characters "
            "WHERE entity_id IS NOT NULL AND name IS NOT NULL"
        ):
            eid = str(r["entity_id"])
            lst = chars_by_ent.setdefault(eid, [])
            if len(lst) < 5:
                nm = str(r["name"]).strip()
                if nm and nm not in lst:
                    lst.append(nm)

        profiles: list[tuple[str, str]] = []
        for e in ents:
            eid = str(e["entity_id"])
            title = e["title_zh"] or e["primary_title"] or ""
            alt_nicks = rev_aliases.get(title.lower(), [])
            mt = MEDIA_TYPE_LABELS.get(str(e["media_type"] or ""), str(e["media_type"] or ""))
            parts = [f"标题：{title}"]
            if alt_nicks:
                parts.append(f"简称：{'/'.join(alt_nicks)}")
            if e["title_orig"] and e["title_orig"] != title:
                parts.append(f"原名：{e['title_orig']}")
            meta_str = f"类型：{mt}"
            if e["year"]:
                meta_str += f" {e['year']}年"
            if e["region"]:
                meta_str += f" {e['region']}"
            parts.append(meta_str)
            if eid in tags_by_ent:
                parts.append("标签：" + "、".join(tags_by_ent[eid]))
            if eid in chars_by_ent:
                parts.append("角色：" + "、".join(chars_by_ent[eid]))
            desc = desc_by_ent.get(eid) or (e["brief_summary"] or "")
            if desc:
                parts.append("简介：" + desc)
            text = " | ".join(parts)[:max_chars]
            profiles.append((eid, text))
        return profiles
    finally:
        conn.close()


def _request_embeddings(
    api_base: str,
    api_key: str,
    model: str,
    texts: list[str],
    retries: int = 5,
) -> list[list[float]]:
    url = api_base.rstrip("/") + "/embeddings"
    payload = json.dumps({"model": model, "input": texts}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": UA,
    }
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            data = body.get("data") or []
            data.sort(key=lambda item: int(item.get("index", 0)))
            vecs = [item["embedding"] for item in data]
            if len(vecs) != len(texts):
                raise RuntimeError(f"返回向量数 {len(vecs)} != 请求数 {len(texts)}")
            return vecs
        except urllib.error.HTTPError as exc:
            last_err = exc
            wait = 10 if exc.code == 429 else 3 * (attempt + 1)
            print(f"  [HTTP {exc.code}] 等待 {wait}s 后重试...", flush=True)
            time.sleep(wait)
        except Exception as exc:
            last_err = exc
            time.sleep(3 * (attempt + 1))
    assert last_err is not None
    raise last_err


def main() -> int:
    parser = argparse.ArgumentParser(description="离线构建 CF bge-m3 float16 模糊寻作向量索引")
    parser.add_argument("--db", default="dist/yuridb.sqlite", help="输入 yuridb.sqlite 路径")
    parser.add_argument(
        "--out-dir",
        default="dist",
        help="输出目录（生成 embeddings_fp16.npy 与 embeddings_meta.json）",
    )
    parser.add_argument("--cache-dir", default="dist/build_cache/cf_emb", help="分批断点缓存目录")
    parser.add_argument(
        "--api-base",
        default=os.environ.get("EMBED_API_BASE", ""),
        help="OpenAI 兼容 Embedding API Base",
    )
    parser.add_argument("--api-key", default=os.environ.get("EMBED_API_KEY", ""), help="API Key")
    parser.add_argument("--model", default="@cf/baai/bge-m3", help="嵌入模型名")
    parser.add_argument("--batch-size", type=int, default=48, help="每批文本条数")
    args = parser.parse_args()

    if not args.api_base or not args.api_key:
        print(
            "错误：请通过 --api-base / --api-key 或环境变量 EMBED_API_BASE / EMBED_API_KEY 提供凭据。",
            file=sys.stderr,
        )
        return 2

    db_path = Path(args.db)
    out_dir = Path(args.out_dir)
    cache_dir = Path(args.cache_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    profiles = load_entity_profiles(db_path)
    total = len(profiles)
    print(f"共加载 {total} 个 keep 实体画像，模型={args.model}，batch={args.batch_size}", flush=True)

    all_chunks: list[np.ndarray] = []
    entity_ids = [eid for eid, _ in profiles]
    bsize = max(1, args.batch_size)
    t0 = time.time()

    for start in range(0, total, bsize):
        batch = profiles[start : start + bsize]
        batch_idx = start // bsize
        cf = cache_dir / f"b{batch_idx:04d}.npy"
        if cf.is_file():
            arr = np.load(str(cf))
            if arr.shape[0] == len(batch):
                all_chunks.append(arr)
                continue
        texts = [txt for _, txt in batch]
        vecs = _request_embeddings(args.api_base, args.api_key, args.model, texts)
        arr = np.asarray(vecs, dtype=np.float32)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms = np.where(norms > 1e-12, norms, 1.0)
        arr = (arr / norms).astype(np.float16)
        np.save(str(cf), arr)
        all_chunks.append(arr)
        done = min(start + len(batch), total)
        if batch_idx % 10 == 0 or done == total:
            print(f"  进度：{done}/{total} ({done * 100 / total:.1f}%) | 用时 {time.time() - t0:.1f}s", flush=True)
        time.sleep(0.15)

    mat = np.concatenate(all_chunks, axis=0)
    npy_path = out_dir / "embeddings_fp16.npy"
    meta_path = out_dir / "embeddings_meta.json"
    np.save(str(npy_path), mat)
    meta = {
        "model": args.model,
        "dim": int(mat.shape[1]),
        "count": int(mat.shape[0]),
        "dtype": "float16",
        "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "entity_ids": entity_ids,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    print(
        f"✅ 构建完成：{npy_path} ({npy_path.stat().st_size / 1048576:.2f} MB), "
        f"shape={mat.shape}, meta={meta_path}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
