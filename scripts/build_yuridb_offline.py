#!/usr/bin/env python3
"""本地 PC 离线构建 yuridb.sqlite 工具（严禁在树莓派 SD 卡上跑全量抓取）。

支持三种模式：
  1. sample      — 秒级生成内置示例库（用于插件联调与群聊试跑）
  2. fetch-live  — 从公开数据源（Bangumi 官方 Archive / VNDB Kana API / AniList GraphQL）
                   离线拉取真实百合作品、角色、CV 与生日，按 YuriDB Schema v2 + 纯度过滤构建
  3. from-jsonl  — 从 Akarin-qwq/YuriDB 的 data/canonical/*.jsonl 构建 yuridb.sqlite

用法示例：
  python scripts/build_yuridb_offline.py sample -o dist/yuridb.sqlite
  python scripts/build_yuridb_offline.py fetch-live --sources bangumi,vndb,anilist -o dist/yuridb.sqlite --gzip
  python scripts/build_yuridb_offline.py from-jsonl --canonical-dir ../YuriDB/data/canonical -o dist/yuridb.sqlite
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

# 允许直接运行脚本而无需安装包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yuridb.builder import build_sqlite_database

UA = "astrbot-plugin-yuridb-builder/0.1 (local offline build)"
BGM_LATEST_META_URL = "https://raw.githubusercontent.com/bangumi/Archive/master/aux/latest.json"

# 对齐 Akarin-qwq/YuriDB pipeline/transform/v3_purity_filter.py 硬排除规则
PURITY_EXCLUDE_TAGS = frozenset({
    "male protagonist",
    "both male and female love interests",
    "love interest's gender choice",
    "mixed gender harem",
    "gender bending", "ts", "tsf", "性转", "性転換", "性转换", "性转题材",
    "伪娘", "偽娘", "女装", "女装少年", "女装主人公", "伪郎系", "伪娘漫", "伪娘题材", "变身男主",
    "transgender protagonist", "transgender heroine", "transgender",
    "transgender support character", "trans woman on trans woman", "trans woman on female",
    "trans man", "trans man on female",
    "futanari", "futanari on female", "futanari protagonist", "futanari heroine",
    "futanari protagonist's harem", "futa", "扶她", "扶他", "扶他?", "扶她×女性",
    "dickgirl on female", "dickgirl on dickgirl",
    "sex between a female and a gender non-conforming individual",
    "boy x boy romance", "boys' love", "bl", "耽美", "男同", "male homosexual ntr",
    "netorare", "ntr",
    "heterosexual",
    "伪百合", "偽百合",
    "group sex of one female and several males",
    "consensual group sex of one female and several males",
    "group sex of one male and several females",
    "group sex of multiple females and males",
    "clothed male naked female",
})
PURITY_EXCLUDE_PAT = re.compile(
    r"futa|扶[她他]|gender[ -]?bend|性転|性转|伪娘|偽娘|女装|男娘|dickgirl|netorare|\bntr\b",
    re.I,
)


def _enable_ipv4_only() -> None:
    """部分网络下 IPv6 出口会导致 api.vndb.org 超时，优先 IPv4。"""
    orig = socket.getaddrinfo

    def _ipv4_getaddrinfo(*args: Any, **kwargs: Any) -> Any:
        res = orig(*args, **kwargs)
        v4 = [r for r in res if r[0] == socket.AF_INET]
        return v4 or res

    socket.getaddrinfo = _ipv4_getaddrinfo  # type: ignore[assignment]


def _strip_bbcode_html(text: str | None) -> str | None:
    if not text:
        return None
    s = re.sub(r"\[/?[a-zA-Z0-9_=:*\"'/. -]+\]", "", text)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or None


def _parse_infobox(text: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not text:
        return out
    for line in text.splitlines():
        m = re.match(r"\s*\|\s*([^=|]+?)\s*=\s*(.+)", line)
        if m:
            k, v = m.group(1).strip(), m.group(2).strip()
            if k not in out and v and not v.startswith("{"):
                out[k] = v
    return out


def _parse_birthday_text(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    # 支持 "2月19日" / "02-19" / "2000年2月19日" / "02/19"
    m_cn = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?", s)
    if m_cn:
        mo, dy = int(m_cn.group(1)), int(m_cn.group(2))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"0000-{mo:02d}-{dy:02d}"
    m_iso = re.search(r"(?:(\d{1,4})[-/])?(\d{1,2})[-/](\d{1,2})", s)
    if m_iso:
        mo, dy = int(m_iso.group(2)), int(m_iso.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            yr = m_iso.group(1) or "0000"
            return f"{int(yr):04d}-{mo:02d}-{dy:02d}"
    return None


def _classify_purity(work: dict[str, Any], extra_raw_tags: list[str] | None = None) -> str:
    all_tags = [
        *(work.get("tags") or []),
        *(work.get("plot_tags") or []),
        *(work.get("ending_tags") or []),
        *(extra_raw_tags or []),
    ]
    for raw_t in all_tags:
        low = str(raw_t or "").strip().lower()
        if not low:
            continue
        if low in PURITY_EXCLUDE_TAGS or PURITY_EXCLUDE_PAT.search(low):
            return "excluded"
    return "keep"


def _http_json(url: str, payload: dict[str, Any] | None = None, retries: int = 6) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"User-Agent": UA}
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                url, data=data, headers=headers, method="POST" if data else "GET"
            )
            with urllib.request.urlopen(req, timeout=50) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After")
                wait_sec = int(retry_after) + 2 if retry_after and retry_after.isdigit() else 62
                print(f"  [429 限速] 等待 {wait_sec}s 后重试...", flush=True)
                time.sleep(wait_sec)
            else:
                time.sleep(3 * (attempt + 1))
        except Exception as exc:
            last_err = exc
            time.sleep(3 * (attempt + 1))
    assert last_err is not None
    raise last_err


def _download_file(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    existing = tmp.stat().st_size if tmp.exists() else 0
    headers = {"User-Agent": UA}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        is_resume = resp.status == 206 and existing > 0
        total_len = resp.headers.get("Content-Length")
        total_bytes = (int(total_len) + existing) if (total_len and is_resume) else (
            int(total_len) if total_len else 0
        )
        mode = "ab" if is_resume else "wb"
        written = existing if is_resume else 0
        last_log = time.time()
        with open(tmp, mode) as out_f:
            while True:
                chunk = resp.read(1024 * 512)
                if not chunk:
                    break
                out_f.write(chunk)
                written += len(chunk)
                now = time.time()
                if now - last_log >= 5.0:
                    mb = written / (1024 * 1024)
                    if total_bytes:
                        pct = written * 100.0 / total_bytes
                        print(
                            f"  下载进度：{mb:.1f} / {total_bytes / (1024 * 1024):.1f} MB ({pct:.1f}%)",
                            flush=True,
                        )
                    else:
                        print(f"  下载进度：{mb:.1f} MB", flush=True)
                    last_log = now
    tmp.replace(dest)
    print(f"  下载完成：{dest} ({dest.stat().st_size / (1024 * 1024):.1f} MB)", flush=True)
    return dest


# ---------- 模式 1：内置示例库 ----------

def build_sample_dataset() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """生成涵盖多媒介/跨源融合/排雷标签/角色 CV 的示例语料。"""
    entities = [
        {
            "entity_id": "ent:yagakimi",
            "primary_title": "终将成为你",
            "title_zh": "终将成为你",
            "title_orig": "やがて君になる",
            "title_en": "Bloom Into You",
            "media_type": "manga",
            "year": 2015,
            "score": 8.6,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["bangumi", "anilist"],
            "source_ids": ["bangumi:134204", "anilist:86218"],
            "brief_summary": "不懂恋爱感情的小糸侑与学生会前辈七海灯子之间细腻动人的青春百合故事。",
        },
        {
            "entity_id": "ent:adashima",
            "primary_title": "安达与岛村",
            "title_zh": "安达与岛村",
            "title_orig": "安達としまむら",
            "title_en": "Adachi and Shimamura",
            "media_type": "light_novel",
            "year": 2013,
            "score": 8.1,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["bangumi", "anilist"],
            "source_ids": ["bangumi:106818", "anilist:99291"],
            "brief_summary": "在体育馆二楼翘课相识的两名女高中生，距离一点点拉近的温柔日常恋爱。",
        },
        {
            "entity_id": "ent:madoka",
            "primary_title": "魔法少女小圆",
            "title_zh": "魔法少女小圆",
            "title_orig": "魔法少女まどか☆マギカ",
            "title_en": "Puella Magi Madoka Magica",
            "media_type": "anime",
            "year": 2011,
            "score": 8.6,
            "yuri_confidence": "medium",
            "purity_status": "keep",
            "sources": ["bangumi"],
            "source_ids": ["bangumi:9717"],
            "brief_summary": "围绕魔法少女残酷命运与晓美焰无数次轮回守护的经典原创动画。",
        },
        {
            "entity_id": "ent:hanahira",
            "primary_title": "花吻在上",
            "title_zh": "花吻在上",
            "title_orig": "その花びらにくちづけを",
            "title_en": "A Kiss for the Petals",
            "media_type": "vn",
            "year": 2006,
            "score": 7.4,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["vndb"],
            "source_ids": ["vndb:v917"],
            "brief_summary": "圣米卡艾尔女子学园的经典纯甜女校百合视觉小说系列。",
        },
        {
            "entity_id": "ent:baishuang",
            "primary_title": "寄甡 Symbiotic Love",
            "title_zh": "寄甡 Symbiotic Love",
            "title_orig": "寄甡",
            "title_en": "Symbiotic Love",
            "media_type": "vn",
            "region": "CN",
            "year": 2021,
            "score": 8.2,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["cngal", "vndb"],
            "source_ids": ["cngal:24", "vndb:v29612"],
            "brief_summary": "国产民国背景百合视觉小说，两位少女在动荡年代中彼此救赎与相守。",
        },
        {
            "entity_id": "ent:citrus",
            "primary_title": "柑橘味香气",
            "title_zh": "柑橘味香气",
            "title_orig": "citrus",
            "title_en": "Citrus",
            "media_type": "manga",
            "year": 2012,
            "score": 6.9,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["bangumi"],
            "source_ids": ["bangumi:100525"],
            "brief_summary": "辣妹蓝原柚子与黑长直学生会长义妹蓝原芽衣的校园同居恋爱漫画。",
        },
        {
            "entity_id": "ent:mygo",
            "primary_title": "BanG Dream! It's MyGO!!!!!",
            "title_zh": "BanG Dream! It's MyGO!!!!!",
            "title_orig": "BanG Dream! It's MyGO!!!!!",
            "title_en": "BanG Dream! It's MyGO!!!!!",
            "media_type": "anime",
            "year": 2023,
            "score": 8.4,
            "yuri_confidence": "medium",
            "purity_status": "keep",
            "sources": ["bangumi"],
            "source_ids": ["bangumi:428735"],
            "brief_summary": "迷失的少女们在碰撞与重力纠葛中重新组起乐队的一辈子故事。",
        },
        {
            "entity_id": "ent:wataten",
            "primary_title": "摇曳百合",
            "title_zh": "摇曳百合",
            "title_orig": "ゆるゆり",
            "title_en": "YuruYuri",
            "media_type": "anime",
            "year": 2011,
            "score": 7.6,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["bangumi"],
            "source_ids": ["bangumi:14588"],
            "brief_summary": "七森中学娱乐部四名女生轻松搞笑的校园日常轻百合动画。",
        },
        {
            "entity_id": "ent:kindred",
            "primary_title": "屋上的百合灵",
            "title_zh": "屋上的百合灵",
            "title_orig": "屋上の百合霊さん",
            "title_en": "Kindred Spirits on the Roof",
            "media_type": "vn",
            "year": 2012,
            "score": 8.4,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["vndb"],
            "source_ids": ["vndb:v8508"],
            "brief_summary": "女校屋顶上两只幽灵牵线搭桥，见证校园里多对少女恋情开花结果的纯甜名作。",
        },
        {
            "entity_id": "ent:fatal_twelve",
            "primary_title": "Fatal Twelve",
            "title_zh": "Fatal Twelve",
            "title_orig": "Fatal Twelve",
            "title_en": "Fatal Twelve",
            "media_type": "vn",
            "year": 2018,
            "score": 7.9,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "sources": ["vndb"],
            "source_ids": ["vndb:v19843"],
            "brief_summary": "意外卷入命运选拔仪式的女高中生狮子舞凛花，在生死悬疑抉择中面对重要之人的故事。",
        },
    ]

    works = [
        {
            "id": "bangumi:134204",
            "entity_id": "ent:yagakimi",
            "source": "bangumi",
            "media_type": "manga",
            "title": "终将成为你",
            "title_original": "やがて君になる",
            "title_en": "Bloom Into You",
            "year": 2015,
            "score": 8.6,
            "votes": 4200,
            "popularity": 9800,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "chapters": 45,
            "urls": ["https://bgm.tv/subject/134204"],
            "description": "不懂恋爱感情的小糸侑，在学生会遇到了拒绝所有人告白的七海灯子，两人的关系悄然发生改变。",
            "tags": ["百合", "校园", "恋爱", "青春", "治愈"],
            "ending_tags": ["Only Good Endings"],
            "plot_tags": ["School Club"],
            "characters": [
                {
                    "name": "小糸侑",
                    "original": "小糸侑",
                    "role": "主角",
                    "cv": "高田忧希",
                    "position": "主线",
                    "explicitness": "明确交往",
                    "mutuality": "双向",
                    "birthday": "0000-04-05",
                    "description": "渴望体会恋爱心情的高一女生，擅长吐槽与照顾他人。",
                },
                {
                    "name": "七海灯子",
                    "original": "七海燈子",
                    "role": "主角",
                    "cv": "寿美菜子",
                    "position": "主线",
                    "explicitness": "明确交往",
                    "mutuality": "双向",
                    "birthday": "0000-02-19",
                    "description": "品学兼优的学生会前辈，内心背负着成为姐姐替身的执念。",
                },
            ],
            "enrichments": {
                "wikipedia": {
                    "title": "终将成为你",
                    "url": "https://zh.wikipedia.org/wiki/%E7%B5%82%E5%B0%87%E6%88%90%E7%82%BA%E4%BD%A0",
                    "extract": (
                        "《终将成为你》由仲谷鳰创作，2015年至2019年连载于《月刊Comic电击大王》。"
                        "全作围绕自我认同与双向奔赴展开，最终以温暖的 HE 收尾。"
                    ),
                }
            },
        },
        {
            "id": "anilist:86218",
            "entity_id": "ent:yagakimi",
            "source": "anilist",
            "media_type": "manga",
            "title": "Bloom Into You",
            "title_original": "やがて君になる",
            "title_en": "Bloom Into You",
            "year": 2015,
            "score": 85,
            "popularity": 85000,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://anilist.co/manga/86218"],
            "description": "Yuu has always loved shoujo manga and awaits the day she gets a love confession.",
            "tags": ["Yuri", "Romance", "Drama", "School"],
        },
        {
            "id": "bangumi:106818",
            "entity_id": "ent:adashima",
            "source": "bangumi",
            "media_type": "light_novel",
            "title": "安达与岛村",
            "title_original": "安達としまむら",
            "title_en": "Adachi and Shimamura",
            "year": 2013,
            "score": 8.1,
            "votes": 2100,
            "popularity": 6400,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://bgm.tv/subject/106818"],
            "description": "在体育馆二楼相遇的安达樱与岛村抱月，一起打乒乓球、聊琐事，关系逐渐超越友人。",
            "tags": ["百合", "校园", "日常", "恋爱", "治愈"],
            "ending_tags": ["Only Good Endings"],
            "characters": [
                {
                    "name": "安达樱", "original": "安達桜",
                    "role": "主角", "cv": "鬼头明里", "birthday": "0000-04-21",
                },
                {
                    "name": "岛村抱月", "original": "島村抱月",
                    "role": "主角", "cv": "伊藤美来", "birthday": "0000-04-10",
                },
            ],
        },
        {
            "id": "bangumi:9717",
            "entity_id": "ent:madoka",
            "source": "bangumi",
            "media_type": "anime",
            "title": "魔法少女小圆",
            "title_original": "魔法少女まどか☆マギカ",
            "title_en": "Puella Magi Madoka Magica",
            "year": 2011,
            "score": 8.6,
            "votes": 25000,
            "popularity": 30000,
            "yuri_confidence": "medium",
            "purity_status": "keep",
            "episodes": 12,
            "urls": ["https://bgm.tv/subject/9717"],
            "description": "平凡的初中生鹿目圆遇到神秘转校生晓美焰与丘比，卷入残酷而宏大的魔法少女命运。",
            "tags": ["百合", "魔法少女", "致郁", "悬疑", "奇幻", "原创"],
            "plot_tags": ["Time Loop", "Psychological"],
            "characters": [
                {
                    "name": "鹿目圆", "original": "鹿目まどか",
                    "role": "主角", "cv": "悠木碧", "birthday": "0000-10-03",
                },
                {
                    "name": "晓美焰", "original": "暁美ほむら",
                    "role": "主角", "cv": "斋藤千和", "birthday": "0000-02-22",
                },
            ],
        },
        {
            "id": "vndb:v917",
            "entity_id": "ent:hanahira",
            "source": "vndb",
            "media_type": "vn",
            "title": "花吻在上",
            "title_original": "その花びらにくちづけを",
            "title_en": "A Kiss for the Petals",
            "year": 2006,
            "score": 7.4,
            "votes": 1500,
            "popularity": 4500,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://vndb.org/v917"],
            "description": "女校纯爱百合经典系列，甜度极高、全女阵容。",
            "tags": ["百合", "校园", "恋爱", "治愈", "性行为描写"],
            "ending_tags": ["Only Good Endings"],
            "plot_tags": ["All-girls School"],
        },
        {
            "id": "cngal:24",
            "entity_id": "ent:baishuang",
            "source": "cngal",
            "media_type": "vn",
            "region": "CN",
            "title": "寄甡 Symbiotic Love",
            "title_original": "寄甡",
            "title_en": "Symbiotic Love",
            "year": 2021,
            "score": 8.2,
            "votes": 600,
            "popularity": 2200,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://www.cngal.org/entries/index/24"],
            "description": "白露社出品的国产民国风百合视觉小说，刻画乱世中两位少女细腻深沉的羁绊。",
            "tags": ["百合", "恋爱", "历史", "Drama"],
            "ending_tags": ["Multiple Endings", "Bad Ending(s)"],
            "characters": [
                {"name": "紫娑", "original": "紫娑", "role": "主角", "cv": "闲踏梧桐"},
                {"name": "梓婳", "original": "梓婳", "role": "主角", "cv": "龟娘"},
            ],
            "main_page": "《寄甡》由白露社制作，以民国江南水乡为舞台，含多条结局分支。",
        },
        {
            "id": "vndb:v29612",
            "entity_id": "ent:baishuang",
            "source": "vndb",
            "media_type": "vn",
            "region": "CN",
            "title": "Symbiotic Love",
            "title_original": "寄甡",
            "title_en": "Symbiotic Love",
            "year": 2021,
            "score": 8.0,
            "votes": 180,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://vndb.org/v29612"],
            "description": "Chinese historical yuri visual novel.",
            "tags": ["Yuri", "Historical", "Drama"],
            "ending_tags": ["Bad Ending(s)", "Multiple Endings"],
        },
        {
            "id": "bangumi:100525",
            "entity_id": "ent:citrus",
            "source": "bangumi",
            "media_type": "manga",
            "title": "柑橘味香气",
            "title_original": "citrus",
            "title_en": "Citrus",
            "year": 2012,
            "score": 6.9,
            "votes": 3200,
            "popularity": 8000,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://bgm.tv/subject/100525"],
            "description": "从未谈过恋爱的辣妹柚子因母亲再婚转入女校，与黑发学生会长芽衣展开同居生活。",
            "tags": ["百合", "校园", "恋爱", "同居题材", "Drama"],
            "characters": [
                {"name": "蓝原柚子", "original": "藍原柚子", "role": "主角", "cv": "竹达彩奈"},
                {"name": "蓝原芽衣", "original": "藍原芽衣", "role": "主角", "cv": "津田美波"},
            ],
        },
        {
            "id": "bangumi:428735",
            "entity_id": "ent:mygo",
            "source": "bangumi",
            "media_type": "anime",
            "title": "BanG Dream! It's MyGO!!!!!",
            "title_original": "BanG Dream! It's MyGO!!!!!",
            "title_en": "BanG Dream! It's MyGO!!!!!",
            "year": 2023,
            "score": 8.4,
            "votes": 18000,
            "popularity": 22000,
            "yuri_confidence": "medium",
            "purity_status": "keep",
            "episodes": 13,
            "urls": ["https://bgm.tv/subject/428735"],
            "description": "“可以和我组一辈子乐队吗？”围绕少女乐队情感冲突与和解展开的青春群像剧。",
            "tags": ["百合", "乐队", "音乐", "校园", "青春", "原创", "Drama"],
            "characters": [
                {"name": "高松灯", "original": "高松燈", "role": "主角", "cv": "羊宫妃那", "birthday": "0000-11-22"},
                {"name": "千早爱音", "original": "千早愛音", "role": "主角", "cv": "立石凛", "birthday": "0000-09-08"},
            ],
        },
        {
            "id": "bangumi:14588",
            "entity_id": "ent:wataten",
            "source": "bangumi",
            "media_type": "anime",
            "title": "摇曳百合",
            "title_original": "ゆるゆり",
            "title_en": "YuruYuri",
            "year": 2011,
            "score": 7.6,
            "votes": 7500,
            "popularity": 12000,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "episodes": 12,
            "urls": ["https://bgm.tv/subject/14588"],
            "description": "七森中学娱乐部的日常搞笑校园轻百合名作。",
            "tags": ["百合", "校园", "日常", "搞笑", "治愈", "轻百合"],
            "ending_tags": ["Only Good Endings"],
            "plot_tags": ["School Club"],
        },
        {
            "id": "vndb:v8508",
            "entity_id": "ent:kindred",
            "source": "vndb",
            "media_type": "vn",
            "title": "屋上的百合灵",
            "title_original": "屋上の百合霊さん",
            "title_en": "Kindred Spirits on the Roof",
            "year": 2012,
            "score": 8.4,
            "votes": 2300,
            "popularity": 5600,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://vndb.org/v8508"],
            "description": "纯甜女校群像百合视觉小说，讲述多对少女互相倾心的温暖故事。",
            "tags": ["百合", "校园", "恋爱", "日常", "治愈"],
            "ending_tags": ["Only Good Endings"],
            "plot_tags": ["All-girls School"],
        },
        {
            "id": "vndb:v19843",
            "entity_id": "ent:fatal_twelve",
            "source": "vndb",
            "media_type": "vn",
            "title": "Fatal Twelve",
            "title_original": "Fatal Twelve",
            "title_en": "Fatal Twelve",
            "year": 2018,
            "score": 7.9,
            "votes": 900,
            "popularity": 3100,
            "yuri_confidence": "high",
            "purity_status": "keep",
            "urls": ["https://vndb.org/v19843"],
            "description": "因爆炸事故身亡的少女在“女神的选拔”中为挽回生命与挚爱而展开的悬疑视觉小说。",
            "tags": ["百合", "悬疑", "奇幻", "Drama"],
            "ending_tags": ["Multiple Endings", "Bad Ending(s)", "True Ending"],
            "plot_tags": ["Psychological"],
        },
    ]
    return entities, works


# ---------- 模式 2：从公开源离线拉取并直接生成标准 yuridb.sqlite ----------

def fetch_vndb_works(cache_dir: Path, max_pages: int = 35) -> list[dict[str, Any]]:
    """从 VNDB Kana API 抓取 Girl x Girl Romance (g97) + Romance Only (g1986) 全量 VN（断点续跑）。"""
    api = "https://api.vndb.org/kana/vn"
    fields = (
        "id, title, alttitle, titles{lang, title, main, official}, olang, released, "
        "rating, votecount, description, image{url}, tags{id, name, rating, category, spoiler}"
    )
    vndb_cache = cache_dir / "vndb"
    vndb_cache.mkdir(parents=True, exist_ok=True)

    seen_ids: dict[str, dict[str, Any]] = {}
    for tag_id in ("g97", "g1986"):
        page = 1
        while page <= max_pages:
            cf = vndb_cache / f"{tag_id}_p{page:03d}.json"
            if cf.is_file():
                data = json.loads(cf.read_text(encoding="utf-8"))
            else:
                payload = {
                    "filters": ["and", ["tag", "=", tag_id], ["devstatus", "=", 0]],
                    "fields": fields,
                    "sort": "votecount",
                    "reverse": True,
                    "results": 100,
                    "page": page,
                }
                data = _http_json(api, payload)
                cf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                time.sleep(0.75)

            results = data.get("results") or []
            for item in results:
                seen_ids[item["id"]] = item
            print(
                f"[VNDB:{tag_id}] page {page}: +{len(results)} (unique {len(seen_ids)})",
                flush=True,
            )
            if not data.get("more"):
                break
            page += 1

    works: list[dict[str, Any]] = []
    for vid, item in seen_ids.items():
        titles = item.get("titles") or []
        title_zh = next(
            (t["title"] for t in titles if t.get("lang") in ("zh-Hans", "zh-Hant") and t.get("title")),
            None,
        )
        title_ja = (
            next((t["title"] for t in titles if t.get("lang") == "ja" and t.get("title")), None)
            or item.get("alttitle")
        )
        title_en = (
            next((t["title"] for t in titles if t.get("lang") == "en" and t.get("title")), None)
            or item.get("title")
        )
        rel = str(item.get("released") or "")
        year = int(rel[:4]) if len(rel) >= 4 and rel[:4].isdigit() else None
        rating = item.get("rating")
        score = round(float(rating) / 10.0, 2) if rating else None
        olang = str(item.get("olang") or "").lower()
        region = "CN" if olang in ("zh-hans", "zh-hant", "zh") else None

        general_tags, plot_tags, ending_tags = [], [], []
        all_raw_tag_names: list[str] = []
        g97_rating = 0.0
        has_g1986 = False
        raw_tags_sorted = sorted(
            item.get("tags") or [],
            key=lambda x: -float(x.get("rating") or 0),
        )
        for t in raw_tags_sorted:
            tname = t.get("name") or ""
            if not tname:
                continue
            tr = float(t.get("rating") or 0)
            if tr >= 1.0:
                all_raw_tag_names.append(tname)
            if t.get("id") == "g97":
                g97_rating = max(g97_rating, tr)
            if t.get("id") == "g1986":
                has_g1986 = True
            if "Ending" in tname:
                ending_tags.append(tname)
            elif t.get("category") == "cont" and tr >= 1.5:
                plot_tags.append(tname)
            elif tr >= 1.5:
                general_tags.append(tname)

        conf = "high" if (has_g1986 or g97_rating >= 2.3) else ("medium" if g97_rating >= 1.5 else "low")
        w = {
            "id": f"vndb:{vid}",
            "entity_id": f"ent:vndb:{vid}",
            "source": "vndb",
            "media_type": "vn",
            "region": region,
            "title": title_zh or title_en or title_ja,
            "title_original": title_ja or title_zh,
            "title_en": title_en,
            "year": year,
            "score": score,
            "votes": item.get("votecount"),
            "popularity": item.get("votecount"),
            "yuri_confidence": conf,
            "urls": [f"https://vndb.org/{vid}"],
            "cover_url": (item.get("image") or {}).get("url"),
            "description": _strip_bbcode_html(item.get("description")),
            "tags": general_tags[:20],
            "ending_tags": ending_tags,
            "plot_tags": plot_tags[:15],
            "characters": [],
        }
        w["purity_status"] = _classify_purity(w, extra_raw_tags=all_raw_tag_names)
        works.append(w)
    return works


def fetch_anilist_works(cache_dir: Path, max_pages_per_type: int = 45) -> list[dict[str, Any]]:
    """从 AniList GraphQL 抓取 Yuri 标签全量动画/漫画/轻小说与角色 CV/生日（断点续跑）。"""
    api = "https://graphql.anilist.co"
    query_str = """
    query ($page: Int, $type: MediaType) {
      Page(page: $page, perPage: 50) {
        pageInfo { hasNextPage }
        media(tag: "Yuri", type: $type, sort: POPULARITY_DESC) {
          id format episodes chapters averageScore popularity siteUrl countryOfOrigin
          title { romaji english native }
          startDate { year }
          coverImage { large }
          description(asHtml: false)
          genres
          tags { name rank isGeneralSpoiler }
          characters(sort: [ROLE, RELEVANCE], perPage: 10) {
            edges {
              role
              node {
                name { full native }
                dateOfBirth { month day }
                description(asHtml: false)
              }
              voiceActors(language: JAPANESE, sort: RELEVANCE) { name { full native } }
            }
          }
        }
      }
    }
    """
    al_cache = cache_dir / "anilist"
    al_cache.mkdir(parents=True, exist_ok=True)
    works: list[dict[str, Any]] = []
    for mtype in ("ANIME", "MANGA"):
        page = 1
        while page <= max_pages_per_type:
            cf = al_cache / f"{mtype.lower()}_p{page:03d}.json"
            if cf.is_file():
                page_obj = json.loads(cf.read_text(encoding="utf-8"))
            else:
                resp = _http_json(api, {"query": query_str, "variables": {"page": page, "type": mtype}})
                page_obj = (resp.get("data") or {}).get("Page") or {}
                cf.write_text(json.dumps(page_obj, ensure_ascii=False), encoding="utf-8")
                time.sleep(2.1)  # 遵守 AniList ~30 req/min 限流

            media_list = page_obj.get("media") or []
            for m in media_list:
                fmt = str(m.get("format") or "")
                media_type = "anime" if mtype == "ANIME" else ("light_novel" if fmt == "NOVEL" else "manga")
                titles = m.get("title") or {}
                origin = str(m.get("countryOfOrigin") or "").upper()
                region = "CN" if origin == "CN" else None
                yuri_rank = 0
                tags = list(m.get("genres") or [])
                for t in m.get("tags") or []:
                    if t.get("name") == "Yuri":
                        yuri_rank = int(t.get("rank") or 0)
                    if not t.get("isGeneralSpoiler") and int(t.get("rank") or 0) >= 60:
                        tags.append(t["name"])
                conf = "high" if yuri_rank >= 80 else ("medium" if yuri_rank >= 60 else "low")
                chars = []
                for edge in ((m.get("characters") or {}).get("edges") or []):
                    node = edge.get("node") or {}
                    vas = edge.get("voiceActors") or []
                    va_name = None
                    if vas:
                        va_name = (vas[0].get("name") or {}).get("native") or (vas[0].get("name") or {}).get("full")
                    dob = node.get("dateOfBirth") or {}
                    bday = None
                    if dob.get("month") and dob.get("day"):
                        bday = f"0000-{int(dob['month']):02d}-{int(dob['day']):02d}"
                    chars.append({
                        "name": (node.get("name") or {}).get("native") or (node.get("name") or {}).get("full"),
                        "original": (node.get("name") or {}).get("full"),
                        "role": edge.get("role"),
                        "cv": va_name,
                        "birthday": bday,
                        "description": _strip_bbcode_html(node.get("description")),
                    })
                aid = m["id"]
                w = {
                    "id": f"anilist:{aid}",
                    "entity_id": f"ent:anilist:{aid}",
                    "source": "anilist",
                    "media_type": media_type,
                    "region": region,
                    "title": titles.get("native") or titles.get("english") or titles.get("romaji"),
                    "title_original": titles.get("native"),
                    "title_en": titles.get("english") or titles.get("romaji"),
                    "year": (m.get("startDate") or {}).get("year"),
                    "score": m.get("averageScore"),
                    "popularity": m.get("popularity"),
                    "yuri_confidence": conf,
                    "format": fmt,
                    "episodes": m.get("episodes"),
                    "chapters": m.get("chapters"),
                    "urls": [m.get("siteUrl")] if m.get("siteUrl") else [],
                    "cover_url": (m.get("coverImage") or {}).get("large"),
                    "description": _strip_bbcode_html(m.get("description")),
                    "tags": tags,
                    "characters": chars,
                }
                all_al_tags = [t.get("name") or "" for t in (m.get("tags") or []) if int(t.get("rank") or 0) >= 40]
                w["purity_status"] = _classify_purity(w, extra_raw_tags=all_al_tags)
                works.append(w)
            print(f"[AniList:{mtype}] page {page}: +{len(media_list)} (total {len(works)})", flush=True)
            if not (page_obj.get("pageInfo") or {}).get("hasNextPage"):
                break
            page += 1
    return works


def ensure_bangumi_zip(bgm_zip_arg: str, cache_dir: Path) -> Path:
    """获取或自动下载最新 Bangumi Archive dump zip。"""
    if bgm_zip_arg and bgm_zip_arg.lower() != "auto":
        p = Path(bgm_zip_arg)
        if not p.is_file():
            raise FileNotFoundError(f"找不到指定的 Bangumi Archive zip：{p}")
        return p

    meta = _http_json(BGM_LATEST_META_URL)
    dl_url = str(meta["browser_download_url"])
    fname = dl_url.rsplit("/", 1)[-1]
    dest = cache_dir / "bangumi" / fname
    if dest.is_file() and dest.stat().st_size > 100 * 1024 * 1024:
        print(f"[Bangumi Archive] 使用本地缓存：{dest}", flush=True)
        return dest
    print(f"[Bangumi Archive] 开始下载最新官方归档：{dl_url}", flush=True)
    return _download_file(dl_url, dest)


def parse_bangumi_archive_zip(zip_path: Path) -> list[dict[str, Any]]:
    """从 Bangumi 官方 Archive dump zip 提取全量“百合”标签中文条目、角色中文名、生日与 CV。"""
    t0 = time.time()
    book_platform_map = {1001: "manga", 1002: "light_novel", 1003: "other", 1006: "other", 4001: "game"}
    subjects: dict[int, tuple[dict[str, Any], int]] = {}

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        print("[Bangumi Archive] 扫描 subject.jsonlines ...", flush=True)
        with zf.open("subject.jsonlines") as f:
            for raw in io.TextIOWrapper(f, encoding="utf-8"):
                if "百合" not in raw:
                    continue
                d = json.loads(raw)
                stype = d.get("type")
                if stype not in {1, 2, 4}:
                    continue
                tags = d.get("tags") or []
                yuri_votes = max(
                    (int(t.get("count") or 0) for t in tags if t.get("name") == "百合"),
                    default=0,
                )
                if yuri_votes <= 0:
                    continue
                subjects[int(d["id"])] = (d, yuri_votes)
        print(f"[Bangumi Archive] 命中百合条目：{len(subjects)} ({time.time() - t0:.1f}s)", flush=True)

        # 关联 subject -> character
        sc_map: dict[int, list[tuple[int, int]]] = {}
        need_cids: set[int] = set()
        if "subject-characters.jsonlines" in names:
            with zf.open("subject-characters.jsonlines") as f:
                for raw in io.TextIOWrapper(f, encoding="utf-8"):
                    r = json.loads(raw)
                    sid = int(r.get("subject_id") or 0)
                    if sid in subjects:
                        cid = int(r.get("character_id") or 0)
                        sc_map.setdefault(sid, []).append((cid, int(r.get("type") or 0)))
                        need_cids.add(cid)
        print(f"[Bangumi Archive] 关联角色：{len(need_cids)}", flush=True)

        # 关联 character -> CV (person)
        char_cv_pids: dict[tuple[int, int], int] = {}
        need_pids: set[int] = set()
        if need_cids and "person-characters.jsonlines" in names:
            with zf.open("person-characters.jsonlines") as f:
                for raw in io.TextIOWrapper(f, encoding="utf-8"):
                    r = json.loads(raw)
                    sid = int(r.get("subject_id") or 0)
                    cid = int(r.get("character_id") or 0)
                    if sid in subjects and cid in need_cids:
                        pid = int(r.get("person_id") or 0)
                        if pid > 0 and (sid, cid) not in char_cv_pids:
                            char_cv_pids[(sid, cid)] = pid
                            need_pids.add(pid)

        # 读取声优姓名
        persons: dict[int, str] = {}
        if need_pids and "person.jsonlines" in names:
            with zf.open("person.jsonlines") as f:
                for raw in io.TextIOWrapper(f, encoding="utf-8"):
                    p = json.loads(raw)
                    pid = int(p.get("id") or 0)
                    if pid in need_pids:
                        info = _parse_infobox(p.get("infobox"))
                        persons[pid] = info.get("简体中文名") or p.get("name") or ""

        # 读取角色中文名、生日与简介
        chars_by_id: dict[int, dict[str, Any]] = {}
        if need_cids and "character.jsonlines" in names:
            with zf.open("character.jsonlines") as f:
                for raw in io.TextIOWrapper(f, encoding="utf-8"):
                    c = json.loads(raw)
                    cid = int(c.get("id") or 0)
                    if cid in need_cids:
                        info = _parse_infobox(c.get("infobox"))
                        chars_by_id[cid] = {
                            "name_zh": info.get("简体中文名"),
                            "name_orig": c.get("name"),
                            "birthday": _parse_birthday_text(info.get("生日")),
                            "description": _strip_bbcode_html(c.get("summary")),
                        }
        print(
            f"[Bangumi Archive] 已加载角色 {len(chars_by_id)} / 声优 {len(persons)} ({time.time() - t0:.1f}s)",
            flush=True,
        )

    role_map = {1: "主角", 2: "配角", 3: "客串"}
    works: list[dict[str, Any]] = []
    for sid, (s, yuri_votes) in subjects.items():
        stype = s.get("type")
        if stype == 2:
            mtype = "anime"
        elif stype == 4:
            mtype = "game"
        else:
            mtype = book_platform_map.get(int(s.get("platform") or 0), "manga")

        raw_tags = s.get("tags") or []
        sorted_tags = sorted(
            (t for t in raw_tags if t.get("name") and int(t.get("count") or 0) >= 3),
            key=lambda t: -int(t.get("count") or 0),
        )
        tag_names = [t["name"] for t in sorted_tags[:18]]
        if "百合" not in tag_names:
            tag_names.append("百合")

        conf = "high" if yuri_votes >= 20 else ("medium" if yuri_votes >= 5 else "low")
        date_str = str(s.get("date") or "")
        year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
        score = s.get("score")
        votes = None
        if isinstance(s.get("score_details"), dict):
            votes = sum(int(v or 0) for v in s["score_details"].values())
        info = _parse_infobox(s.get("infobox"))
        title_en = info.get("英文名") or info.get("别名")
        if title_en and len(title_en) > 120:
            title_en = title_en[:120]

        char_list = []
        for cid, ctype in sc_map.get(sid, [])[:20]:
            c = chars_by_id.get(cid)
            if not c:
                continue
            cv_pid = char_cv_pids.get((sid, cid))
            char_list.append({
                "id": f"bangumi:{sid}::c{cid}",
                "name": c["name_zh"] or c["name_orig"],
                "original": c["name_orig"],
                "role": role_map.get(ctype),
                "cv": persons.get(cv_pid) if cv_pid else None,
                "birthday": c["birthday"],
                "description": (c["description"] or "")[:400] or None,
            })

        w = {
            "id": f"bangumi:{sid}",
            "entity_id": f"ent:bangumi:{sid}",
            "source": "bangumi",
            "media_type": mtype,
            "title": s.get("name_cn") or s.get("name"),
            "title_original": s.get("name"),
            "title_en": title_en,
            "year": year,
            "score": score,
            "votes": votes,
            "popularity": votes,
            "yuri_confidence": conf,
            "urls": [f"https://bgm.tv/subject/{sid}"],
            "description": (_strip_bbcode_html(s.get("summary")) or "")[:1500] or None,
            "tags": tag_names,
            "characters": char_list,
        }
        w["purity_status"] = _classify_purity(w)
        works.append(w)

    print(f"[Bangumi Archive] 完成提取 {len(works)} 部作品 ({time.time() - t0:.1f}s)", flush=True)
    return works


def fetch_bangumi_api_works(
    cache_dir: Path,
    *,
    max_book_items: int = 3000,
    workers: int = 8,
) -> list[dict[str, Any]]:
    """通过 Bangumi 官方 v0/search/subjects API 并发分页拉取中文百合条目（断点续跑）。

    注：Bangumi v0 search 接口单次查询硬限制 offset < 1000（最多 50 页 × 20 条）。
    对书籍(type=1)通过「按热度 + 按排名 + 2023+新作」多切片去重突破 1000 限制。
    """
    api_base = "https://api.bgm.tv/v0/search/subjects"
    bgm_cache = cache_dir / "bgm_api"
    bgm_cache.mkdir(parents=True, exist_ok=True)
    page_size = 20
    api_offset_cap = 1000

    def _fetch_page(
        stype: int,
        offset: int,
        sort: str = "heat",
        extra_filter: dict[str, Any] | None = None,
        slice_tag: str = "",
    ) -> dict[str, Any]:
        prefix = f"t{stype}_{slice_tag}" if slice_tag else f"t{stype}"
        cf = bgm_cache / f"{prefix}_o{offset:05d}.json"
        if cf.is_file():
            return json.loads(cf.read_text(encoding="utf-8"))
        url = f"{api_base}?limit={page_size}&offset={offset}"
        filt: dict[str, Any] = {"tag": ["百合"], "type": [stype]}
        if extra_filter:
            filt.update(extra_filter)
        payload = {"sort": sort, "filter": filt}
        data = _http_json(url, payload, retries=6)
        cf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return data

    raw_items: dict[int, dict[str, Any]] = {}
    # (stype, sort, extra_filter, slice_tag, cap, label)
    slices: list[tuple[int, str, dict[str, Any] | None, str, int, str]] = [
        (2, "heat", None, "", api_offset_cap, "anime:heat"),
        (4, "heat", None, "", api_offset_cap, "game:heat"),
        (1, "heat", None, "", min(api_offset_cap, max_book_items), "book:heat"),
    ]
    if max_book_items > 1000:
        slices.append((1, "rank", None, "rank", api_offset_cap, "book:rank"))
    if max_book_items > 2000:
        slices.append((1, "heat", {"air_date": [">=2023-01-01"]}, "2023p", api_offset_cap, "book:2023+"))

    for stype, sort, extra_filter, slice_tag, cap, label in slices:
        first = _fetch_page(stype, 0, sort=sort, extra_filter=extra_filter, slice_tag=slice_tag)
        total = min(int(first.get("total") or 0), cap, api_offset_cap)
        for item in first.get("data") or []:
            raw_items[int(item["id"])] = item
        offsets = list(range(page_size, total, page_size))
        print(
            f"[Bangumi API:{label}] 目标 {total} 条（共 {len(offsets) + 1} 页，并发={workers}）...",
            flush=True,
        )
        done_pages = 1
        if offsets:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {
                    pool.submit(_fetch_page, stype, off, sort, extra_filter, slice_tag): off
                    for off in offsets
                }
                for fut in as_completed(futs):
                    try:
                        d = fut.result()
                        for item in d.get("data") or []:
                            raw_items[int(item["id"])] = item
                    except Exception as exc:
                        print(f"  [Bangumi API:{label}] offset={futs[fut]} 失败跳过：{exc}", flush=True)
                    done_pages += 1
                    if done_pages % 25 == 0 or done_pages == len(offsets) + 1:
                        print(
                            f"  [Bangumi API:{label}] 进度 {done_pages}/{len(offsets) + 1} 页 "
                            f"(去重累计 {len(raw_items)})",
                            flush=True,
                        )

    works: list[dict[str, Any]] = []
    for sid, s in raw_items.items():
        stype = int(s.get("type") or 0)
        plat = str(s.get("platform") or "").strip()
        if stype == 2:
            mtype = "anime"
        elif stype == 4:
            mtype = "game"
        else:
            if "小说" in plat:
                mtype = "light_novel"
            elif "画集" in plat or "同人" in plat:
                mtype = "other"
            else:
                mtype = "manga"

        raw_tags = s.get("tags") or []
        yuri_votes = max(
            (int(t.get("count") or 0) for t in raw_tags if t.get("name") == "百合"),
            default=0,
        )
        sorted_tags = sorted(
            (t for t in raw_tags if t.get("name") and int(t.get("count") or 0) >= 3),
            key=lambda t: -int(t.get("count") or 0),
        )
        tag_names = [t["name"] for t in sorted_tags[:18]]
        if "百合" not in tag_names:
            tag_names.append("百合")

        conf = "high" if yuri_votes >= 20 else ("medium" if yuri_votes >= 5 else "low")
        date_str = str(s.get("date") or "")
        year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else None
        rating = s.get("rating") if isinstance(s.get("rating"), dict) else {}
        score = rating.get("score")
        votes = rating.get("total")
        title_en = None
        for box in s.get("infobox") or []:
            if isinstance(box, dict) and box.get("key") in ("英文名", "别名"):
                val = box.get("value")
                if isinstance(val, str) and val.strip():
                    title_en = val.strip()[:120]
                    break
                if isinstance(val, list) and val and isinstance(val[0], dict):
                    v0 = str(val[0].get("v") or "").strip()
                    if v0:
                        title_en = v0[:120]
                        break
        region = None
        if any(t in tag_names for t in ("国产", "中国", "国漫", "国产动画")):
            region = "CN"

        w = {
            "id": f"bangumi:{sid}",
            "entity_id": f"ent:bangumi:{sid}",
            "source": "bangumi",
            "media_type": mtype,
            "region": region,
            "title": s.get("name_cn") or s.get("name"),
            "title_original": s.get("name"),
            "title_en": title_en,
            "year": year,
            "score": score,
            "votes": votes,
            "popularity": votes,
            "yuri_confidence": conf,
            "format": plat or None,
            "urls": [f"https://bgm.tv/subject/{sid}"],
            "cover_url": s.get("image"),
            "description": (_strip_bbcode_html(s.get("summary")) or "")[:1500] or None,
            "tags": tag_names,
            "characters": [],
        }
        all_bgm_tags = [t.get("name") or "" for t in raw_tags if int(t.get("count") or 0) >= 3]
        w["purity_status"] = _classify_purity(w, extra_raw_tags=all_bgm_tags)
        works.append(w)

    print(f"[Bangumi API] 完成拉取 {len(works)} 部中文条目", flush=True)
    return works


def fetch_yca_works(cache_dir: Path) -> list[dict[str, Any]]:
    """拉取/读取 L-M-Sherlock/yuri-classification-archive 的 823 部精选百合关系档案。"""
    dest = cache_dir / "yca_catalog.json"
    if not dest.is_file():
        url = "https://raw.githubusercontent.com/L-M-Sherlock/yuri-classification-archive/main/data/catalog.json"
        print(f"[YCA] 下载 {url} ...", flush=True)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            dest.write_bytes(r.read())

    data = json.loads(dest.read_text(encoding="utf-8"))
    items = data.get("items") or []
    works: list[dict[str, Any]] = []
    for it in items:
        slug = str(it.get("slug") or "").strip()
        if not slug:
            continue
        med_code = str(((it.get("medium") or {}).get("code")) or "")
        if "music_video" in med_code:
            mtype = "other"
        elif "manga" in med_code:
            mtype = "manga"
        elif "novel" in med_code:
            mtype = "light_novel"
        elif "game" in med_code or "vn" in med_code:
            mtype = "vn"
        else:
            mtype = "anime"

        exp_code = str(((it.get("highest_romance_explicitness") or {}).get("code")) or "")
        cent_code = str(((it.get("female_relationship_centrality") or {}).get("code")) or "")
        if exp_code in ("explicit_relationship", "explicit_desire") and cent_code == "main":
            conf = "high"
        elif exp_code in ("explicit_relationship", "explicit_desire", "potential_or_strongly_coded"):
            conf = "medium"
        else:
            conf = "low"

        tags = list(it.get("bangumi_tags") or [])[:15]
        if "百合" not in tags:
            tags.append("百合")
        for cw in it.get("content_warnings") or []:
            cw_lbl = cw.get("label") if isinstance(cw, dict) else str(cw)
            if cw_lbl and cw_lbl not in tags:
                tags.append(cw_lbl)

        chars = []
        for idx, rp in enumerate(it.get("relationship_profiles") or []):
            pname = rp.get("name")
            if not pname:
                continue
            chars.append({
                "id": f"yuri-archive:{slug}::{idx}",
                "name": pname,
                "position": (rp.get("position") or {}).get("label"),
                "explicitness": (rp.get("explicitness") or {}).get("label"),
                "mutuality": (rp.get("mutuality") or {}).get("label"),
            })

        regions = it.get("bangumi_regions") or []
        region = "CN" if any("中国" in str(r) for r in regions) else None
        desc_parts = [it.get("scope_summary")]
        if it.get("official_source_summary"):
            desc_parts.append(str(it["official_source_summary"]))
        if it.get("content_warnings_text"):
            desc_parts.append(f"内容提示：{it['content_warnings_text']}")
        desc = "；".join(str(p).strip() for p in desc_parts if p)

        w = {
            "id": f"yuri-archive:{slug}",
            "entity_id": f"ent:yca:{slug}",
            "source": "yuri-archive",
            "media_type": mtype,
            "region": region,
            "title": it.get("title") or it.get("title_original"),
            "title_original": it.get("title_original"),
            "title_en": it.get("title_english") or it.get("title_romaji"),
            "year": it.get("release_year"),
            "yuri_confidence": conf,
            "format": med_code or None,
            "urls": [it["report_url_absolute"]] if it.get("report_url_absolute") else [],
            "description": desc[:1000] or None,
            "tags": tags,
            "characters": chars,
        }
        w["purity_status"] = _classify_purity(w)
        works.append(w)

    print(f"[YCA] 加载精选关系档案 {len(works)} 部", flush=True)
    return works


def _norm_title_key(text: str | None) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\-_!！?？:：·•~～「」『』()（）\[\]【】.,。，'\"/]+", "", s)


def _media_merge_bucket(media_type: str | None) -> str:
    """Bangumi 将视觉小说归入 game，与 VNDB 的 vn 放在同一桶以便跨源融合。"""
    if media_type in ("vn", "game"):
        return "game_vn"
    return media_type or "other"


def _build_entities_from_works(works: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按标准化原名/英文名 + 媒介桶做跨源实体融合，并回填每条 work 的 entity_id。"""
    parent: list[int] = list(range(len(works)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 同媒介桶内，只要标准化后的原名/英文名/中文名一致（>=3 字符），且年份差 <= 2，即融合为同一实体
    key_index: dict[tuple[str, str], list[int]] = {}
    for idx, w in enumerate(works):
        bucket = _media_merge_bucket(w.get("media_type"))
        keys = set()
        for field in ("title_original", "title_en", "title"):
            k = _norm_title_key(w.get(field))
            if len(k) >= 3:
                keys.add(k)
        for k in keys:
            prev_list = key_index.setdefault((bucket, k), [])
            for prev_idx in prev_list:
                # 不同源才合并，避免同源系列误合并
                if works[prev_idx].get("source") == w.get("source"):
                    continue
                y1, y2 = works[prev_idx].get("year"), w.get("year")
                if y1 and y2 and abs(int(y1) - int(y2)) > 2:
                    continue
                union(prev_idx, idx)
                break
            prev_list.append(idx)

    groups: dict[int, list[dict[str, Any]]] = {}
    for idx, w in enumerate(works):
        groups.setdefault(find(idx), []).append(w)

    prio = {"bangumi": 0, "cngal": 1, "yuri-archive": 2, "vndb": 3, "anilist": 4}
    conf_order = {"high": 0, "medium": 1, "low": 2}
    entities: list[dict[str, Any]] = []

    for seq, members in enumerate(groups.values(), 1):
        members_sorted = sorted(
            members,
            key=lambda m: (prio.get(str(m.get("source")), 99), str(m["id"])),
        )
        ent_id = f"ent:{seq:06d}"
        # 若跨源合并后同时有 vndb(vn) 与 bangumi(game)，统一实体媒介为 vn
        ent_media = (
            "vn"
            if any(m.get("media_type") == "vn" for m in members_sorted)
            else members_sorted[0].get("media_type")
        )
        # 任一成员被判 excluded，整实体降级为 excluded（严格纯度保护）
        ent_purity = (
            "excluded"
            if any(m.get("purity_status") == "excluded" for m in members_sorted)
            else "keep"
        )
        for m in members_sorted:
            m["entity_id"] = ent_id
            m["purity_status"] = ent_purity
            if ent_media == "vn" and m.get("media_type") == "game":
                m["media_type"] = "vn"

        primary = members_sorted[0]
        sources = list(dict.fromkeys(str(m["source"]) for m in members_sorted if m.get("source")))
        source_ids = [str(m["id"]) for m in members_sorted]
        best_conf = min(
            (str(m.get("yuri_confidence") or "medium") for m in members_sorted),
            key=lambda c: conf_order.get(c, 9),
        )
        entities.append({
            "entity_id": ent_id,
            "primary_title": primary.get("title") or primary.get("title_original"),
            "title_zh": primary.get("title"),
            "title_orig": next((m.get("title_original") for m in members_sorted if m.get("title_original")), None),
            "title_en": next((m.get("title_en") for m in members_sorted if m.get("title_en")), None),
            "media_type": ent_media,
            "region": next((m.get("region") for m in members_sorted if m.get("region")), None),
            "year": next((m.get("year") for m in members_sorted if m.get("year")), None),
            "score": next((m.get("score") for m in members_sorted if m.get("score") is not None), None),
            "yuri_confidence": best_conf,
            "purity_status": ent_purity,
            "sources": sources,
            "source_ids": source_ids,
            "cover_url": next((m.get("cover_url") for m in members_sorted if m.get("cover_url")), None),
            "brief_summary": (primary.get("description") or "")[:200] or None,
        })
    return entities


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def main() -> int:
    _enable_ipv4_only()
    parser = argparse.ArgumentParser(description="离线构建 yuridb.sqlite 辅助工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sample = sub.add_parser("sample", help="生成内置示例数据库（秒级，用于快速测试）")
    p_sample.add_argument("-o", "--output", default="dist/yuridb.sqlite", help="输出 sqlite 路径")
    p_sample.add_argument("--gzip", action="store_true", help="同时生成 .sqlite.gz")

    p_live = sub.add_parser("fetch-live", help="从公开数据源离线拉取并构建 yuridb.sqlite")
    p_live.add_argument(
        "--sources",
        default="bangumi_api,vndb,anilist,yca",
        help="数据源，逗号分隔：bangumi_api,bangumi(zip),vndb,anilist,yca",
    )
    p_live.add_argument(
        "--bgm-zip",
        default="auto",
        help="Bangumi Archive dump zip 本地路径，或 auto 自动下载最新归档（仅 sources 含 bangumi 时使用）",
    )
    p_live.add_argument("--bgm-book-limit", type=int, default=3000, help="Bangumi API 书籍最大抓取数（按热度）")
    p_live.add_argument("--bgm-workers", type=int, default=6, help="Bangumi API 并发线程数")
    p_live.add_argument("--cache-dir", default="dist/build_cache", help="断点续跑缓存目录")
    p_live.add_argument("--vndb-pages", type=int, default=35, help="VNDB 每 tag 最大翻页数（每页 100 条）")
    p_live.add_argument("--anilist-pages", type=int, default=45, help="AniList 每媒介最大翻页数（每页 50 条）")
    p_live.add_argument("-o", "--output", default="dist/yuridb.sqlite", help="输出 sqlite 路径")
    p_live.add_argument("--gzip", action="store_true", help="同时生成 .sqlite.gz")

    p_jsonl = sub.add_parser("from-jsonl", help="从 Akarin-qwq/YuriDB 的 data/canonical/*.jsonl 构建")
    p_jsonl.add_argument("--canonical-dir", required=True, help="包含 works.jsonl 与 unified_entities.jsonl 的目录")
    p_jsonl.add_argument("-o", "--output", default="dist/yuridb.sqlite", help="输出 sqlite 路径")
    p_jsonl.add_argument("--gzip", action="store_true", help="同时生成 .sqlite.gz")

    args = parser.parse_args()

    if args.cmd == "sample":
        entities, works = build_sample_dataset()
        res = build_sqlite_database(args.output, entities=entities, works=works, write_gzip=args.gzip)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "fetch-live":
        selected = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
        cache_dir = Path(args.cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        all_works: list[dict[str, Any]] = []
        if "bangumi_api" in selected:
            all_works.extend(
                fetch_bangumi_api_works(
                    cache_dir,
                    max_book_items=args.bgm_book_limit,
                    workers=args.bgm_workers,
                )
            )
        if "bangumi" in selected:
            zip_path = ensure_bangumi_zip(args.bgm_zip, cache_dir)
            all_works.extend(parse_bangumi_archive_zip(zip_path))
        if "vndb" in selected:
            all_works.extend(fetch_vndb_works(cache_dir, max_pages=args.vndb_pages))
        if "anilist" in selected:
            all_works.extend(fetch_anilist_works(cache_dir, max_pages_per_type=args.anilist_pages))
        if "yca" in selected:
            all_works.extend(fetch_yca_works(cache_dir))
        if not all_works:
            print("未拉取到任何作品数据。", file=sys.stderr)
            return 1
        print(f"开始跨源实体融合与 SQLite 构建（原始记录 {len(all_works)} 条）...", flush=True)
        entities = _build_entities_from_works(all_works)
        res = build_sqlite_database(args.output, entities=entities, works=all_works, write_gzip=args.gzip)
        manifest = {
            "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "sources": selected,
            "stats": res,
        }
        manifest_path = Path(args.output).parent / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "from-jsonl":
        cdir = Path(args.canonical_dir)
        works = _load_jsonl(cdir / "works.jsonl")
        ent_file = cdir / "unified_entities.jsonl"
        if ent_file.is_file():
            entities = _load_jsonl(ent_file)
            sid_to_ent = {}
            for e in entities:
                for sid in e.get("source_ids") or []:
                    sid_to_ent[sid] = e["entity_id"]
            for w in works:
                if not w.get("entity_id") and w.get("id") in sid_to_ent:
                    w["entity_id"] = sid_to_ent[w["id"]]
        else:
            entities = _build_entities_from_works(works)
        res = build_sqlite_database(args.output, entities=entities, works=works, write_gzip=args.gzip)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
