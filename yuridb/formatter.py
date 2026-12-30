"""群聊快捷指令参数解析与紧凑消息格式化（面向 QQ 群阅读体验）。"""

from __future__ import annotations

import re
from typing import Any

from yuridb.config import (
    MEDIA_TYPE_LABELS,
    TAG_ALIAS_GROUPS,
    normalize_media_type,
    normalize_region,
)

_KNOWN_TAG_LOWERS: set[str] = set()
for _can, _vars in TAG_ALIAS_GROUPS:
    _KNOWN_TAG_LOWERS.add(_can.lower())
    for _v in _vars:
        _KNOWN_TAG_LOWERS.add(_v.lower())


def parse_find_command_args(raw_args: str) -> dict[str, Any]:
    """解析 `/yuri 找 ...` 的快捷自然参数。

    支持示例：
      /yuri 找 漫画 校园 治愈 -BE -猎奇 2020+ 8分+
      /yuri 找 国产 vn #纯爱 2022-2025
      /yuri 找 魔法少女
    """
    tokens = [t.strip() for t in re.split(r"\s+", (raw_args or "").strip()) if t.strip()]
    media_type: str | None = None
    region: str | None = None
    yuri_confidence: list[str] | None = None
    tags: list[str] = []
    exclude_tags: list[str] = []
    year_min: int | None = None
    year_max: int | None = None
    min_score: float | None = None
    sort_by = "relevance"
    query_words: list[str] = []

    for tok in tokens:
        # 1) 排除标签：-BE / -猎奇 / !BE
        if (tok.startswith("-") or tok.startswith("!")) and len(tok) > 1:
            exclude_tags.append(tok[1:].lstrip("#"))
            continue

        # 2) 显式标签：#校园
        if tok.startswith("#") and len(tok) > 1:
            tags.append(tok[1:])
            continue

        # 3) 年份区间：2020+ / 2020-2025 / <=2022
        m_yr_range = re.fullmatch(r"(\d{4})-(\d{4})", tok)
        if m_yr_range:
            year_min, year_max = int(m_yr_range.group(1)), int(m_yr_range.group(2))
            continue
        m_yr_min = re.fullmatch(r"(?:>=)?(\d{4})\+?", tok)
        if m_yr_min and (tok.endswith("+") or tok.startswith(">=")):
            year_min = int(m_yr_min.group(1))
            continue
        m_yr_max = re.fullmatch(r"<=(\d{4})", tok)
        if m_yr_max:
            year_max = int(m_yr_max.group(1))
            continue

        # 4) 最低评分：8分+ / >=8.5 / 8.0分
        m_score = re.fullmatch(r"(?:>=)?(\d+(?:\.\d+)?)(?:分\+?|分|\+)", tok)
        if m_score and not re.fullmatch(r"\d{4}\+", tok):
            val = float(m_score.group(1))
            if 0 < val <= 100:
                min_score = val
                continue

        # 5) 排序词
        if tok in {"按评分", "高分", "评分"}:
            sort_by = "score"
            continue
        if tok in {"按热度", "热门", "热度"}:
            sort_by = "popularity"
            continue
        if tok in {"按年份", "最新", "新番", "新作"}:
            sort_by = "year"
            continue

        # 6) 纯度快捷词
        if tok in {"纯百", "高纯度", "高纯"}:
            yuri_confidence = ["high"]
            continue

        # 7) 媒介类型
        mt = normalize_media_type(tok)
        if mt and media_type is None:
            media_type = mt
            continue

        # 8) 地区快捷词
        if tok.lower() in {"国产", "国gal", "cn", "china"} and region is None:
            region = normalize_region(tok)
            continue

        # 9) 已知规范/别名标签优先按 tag 过滤，其余作为标题/关键词
        if tok.lower() in _KNOWN_TAG_LOWERS:
            tags.append(tok)
        else:
            query_words.append(tok)

    return {
        "query": " ".join(query_words) if query_words else None,
        "media_type": media_type,
        "region": region,
        "yuri_confidence": yuri_confidence,
        "tags": tags or None,
        "exclude_tags": exclude_tags or None,
        "year_min": year_min,
        "year_max": year_max,
        "min_score": min_score,
        "sort_by": sort_by,
    }


def _media_label(mt: str | None) -> str:
    if not mt:
        return "未知"
    return MEDIA_TYPE_LABELS.get(mt, mt)


def _fmt_score(score: float | None) -> str:
    return f"{score:.1f}/10" if score is not None else "暂无评分"


def format_work_list(result: dict[str, Any], header: str = "检索结果") -> str:
    items = result.get("items") or []
    total = int(result.get("total", len(items)))
    if not items:
        return f"未找到符合条件的百合作品（{header}）。\n提示：可减少筛选条件或换个别名重试。"

    lines = [f"📚 {header}（共命中 {total} 部，展示前 {len(items)} 部）"]
    for idx, it in enumerate(items, 1):
        title = it.get("title") or it.get("title_original") or it.get("id")
        mt = _media_label(it.get("media_type"))
        yr = f"{it['year']}年" if it.get("year") else "年份未知"
        sc = _fmt_score(it.get("score"))
        conf = it.get("yuri_confidence") or "-"
        tags = " / ".join(it.get("top_tags") or [])
        warn = " ⚠️" + "、".join(it["spoiler_warnings"]) if it.get("spoiler_warnings") else ""
        lines.append(f"{idx}. 《{title}》[{mt} · {yr} · {sc} · 百合度:{conf}]{warn}")
        if tags:
            lines.append(f"   标签：{tags}")
        if it.get("short_desc"):
            lines.append(f"   简介：{it['short_desc']}")
    lines.append("💡 发送 `/yuri 查 <作品名>` 查看详情与排雷提示。")
    return "\n".join(lines)


def format_yuripond_list(result: dict[str, Any], header: str = "百合池精标筛选") -> str:
    """格式化 `/yuri 游` 的 YuriPond 精标排雷卡片列表。"""
    items = result.get("items") or []
    total = int(result.get("total", len(items)))
    if not items:
        return f"未在 YuriPond 百合池找到符合条件的百合游戏（{header}）。\n提示：可适当减少筛选条件重试。"

    lines = [f"🪷 {header}（共命中 {total} 部，展示前 {len(items)} 部）"]
    for idx, it in enumerate(items, 1):
        title = it.get("title") or it.get("yuripond_id")
        bits = [
            x
            for x in (
                it.get("female_ratio"),
                it.get("yuri_nature"),
                "官中" if it.get("has_chinese") == "有" else "无官中",
                it.get("region"),
                it.get("rating") if it.get("rating") not in {None, "待确认", "评价体系外"} else None,
                it.get("price"),
            )
            if x
        ]
        warn = " ⚠️" + "；".join(it["warnings"]) if it.get("warnings") else ""
        lines.append(f"{idx}. 《{title}》[{' · '.join(bits)}]{warn}")
        els = " / ".join((it.get("elements") or [])[:6])
        if els:
            lines.append(f"   元素：{els}")
        if it.get("plot"):
            lines.append(f"   简介：{it['plot']}")
    lines.append("💡 数据源：YuriPond 百合池人工精标（29 维度）。")
    return "\n".join(lines)


def format_work_detail(result: dict[str, Any]) -> str:
    status = result.get("status")
    if status == "not_found":
        return f"未在 YuriDB 中找到「{result.get('query', '')}」。可尝试用日文原名、英文名或 `/yuri 找 <关键词>` 搜索。"

    if status == "ambiguous":
        cands = result.get("candidates") or []
        lines = [f"找到多部与「{result.get('query', '')}」相关的作品，请指定更完整的名称或 ID："]
        for i, c in enumerate(cands, 1):
            cid = c.get("entity_id") or c.get("id")
            mt = _media_label(c.get("media_type"))
            yr = f"{c['year']}年" if c.get("year") else "年份未知"
            sc = _fmt_score(c.get("score"))
            lines.append(f"{i}. 《{c.get('title')}》[{mt} · {yr} · {sc}]（ID: {cid}）")
        return "\n".join(lines)

    meta = result.get("meta") or {}
    tags = result.get("tags") or {}
    warnings = result.get("spoiler_warnings") or []

    title = meta.get("primary_title") or result.get("resolved", {}).get("primary_id") or "未知作品"
    lines = [f"📖 《{title}》"]

    alt_names = [
        n for n in (meta.get("title_orig"), meta.get("title_en"))
        if n and n != title
    ]
    if alt_names:
        lines.append("别名：" + " / ".join(alt_names))

    info_parts = [
        _media_label(meta.get("media_type")),
        f"{meta['year']}年" if meta.get("year") else "年份未知",
        _fmt_score(meta.get("score")),
        f"百合度:{meta.get('yuri_confidence') or '-'}",
    ]
    if meta.get("region"):
        info_parts.append(f"地区:{meta['region']}")
    if meta.get("episodes"):
        info_parts.append(f"{meta['episodes']}话")
    elif meta.get("chapters"):
        info_parts.append(f"{meta['chapters']}章")
    lines.append("信息：" + " · ".join(info_parts))

    if warnings:
        lines.append("⚠️ 结局/雷点预警：" + "、".join(warnings))

    yp = result.get("yuripond_profile")
    if isinstance(yp, dict):
        yp_bits = [
            x
            for x in (
                yp.get("female_ratio"),
                yp.get("yuri_nature"),
                "有官中" if yp.get("has_chinese") == "有" else ("无官中" if yp.get("has_chinese") == "无" else None),
                yp.get("region"),
                yp.get("rating"),
                yp.get("price"),
                yp.get("voice_info"),
            )
            if x
        ]
        if yp_bits:
            lines.append("🪷 百合池精标：" + " · ".join(yp_bits))
        if yp.get("controversies"):
            lines.append("   争议设定：" + " / ".join(yp["controversies"]))
        elif yp.get("ai_art") or yp.get("ai_voice"):
            ai_flags = [f for f, on in (("AI绘画", yp.get("ai_art")), ("AI配音", yp.get("ai_voice"))) if on]
            lines.append("   AI标注：" + " / ".join(ai_flags))

    ending = tags.get("ending") or []
    plot = tags.get("plot") or []
    general = tags.get("general") or []
    if ending:
        lines.append("结局标签：" + " / ".join(ending[:6]))
    if plot:
        lines.append("剧情标签：" + " / ".join(plot[:8]))
    if general:
        lines.append("常规标签：" + " / ".join(general[:10]))

    summary = result.get("summary")
    if summary:
        lines.append(f"简介：{summary}")

    chars = result.get("characters")
    if chars:
        char_strs = []
        for c in chars[:6]:
            nm = c.get("name") or c.get("original") or "?"
            cv = f" (CV:{c['cv']})" if c.get("cv") else ""
            char_strs.append(f"{nm}{cv}")
        lines.append("主要角色：" + "、".join(char_strs))

    sources = meta.get("sources") or []
    urls = meta.get("urls") or []
    if sources:
        lines.append("收录来源：" + ", ".join(sources))
    if urls:
        lines.append("参考链接：" + urls[0])

    return "\n".join(lines)


def format_character_list(result: dict[str, Any], query_label: str = "") -> str:
    if result.get("error"):
        return str(result["error"])
    items = result.get("items") or []
    total = int(result.get("total", len(items)))
    if not items:
        return f"未找到与「{query_label}」匹配的角色或 CV 记录。"

    lines = [f"👤 角色/CV 检索结果（共命中 {total} 条，展示前 {len(items)} 条）"]
    for idx, c in enumerate(items, 1):
        name = c.get("name") or c.get("original") or "未知角色"
        orig = f" / {c['original']}" if c.get("original") and c["original"] != name else ""
        work_title = c.get("work_title") or c.get("work_id")
        mt = _media_label(c.get("work_media_type"))
        extras: list[str] = []
        if c.get("role"):
            extras.append(str(c["role"]))
        if c.get("cv"):
            extras.append(f"CV:{c['cv']}")
        if c.get("birthday"):
            extras.append(f"生日:{c['birthday']}")
        if c.get("explicitness"):
            extras.append(str(c["explicitness"]))
        if c.get("mutuality"):
            extras.append(str(c["mutuality"]))
        extra_str = f"（{' · '.join(extras)}）" if extras else ""
        lines.append(f"{idx}. {name}{orig}{extra_str} — 出自《{work_title}》[{mt}]")
        if c.get("description"):
            lines.append(f"   {c['description']}")
    return "\n".join(lines)


def format_db_stats(stats: dict[str, Any]) -> str:
    c = stats.get("counts") or {}
    by_m = stats.get("by_media_type") or {}
    size_mb = stats.get("file_size_mb")
    media_str = " · ".join(
        f"{_media_label(k)} {v}" for k, v in sorted(by_m.items(), key=lambda kv: -kv[1])
    )
    lines = [
        "📊 YuriDB 百合知识库状态",
        f"文件：{stats.get('db_path')}（{size_mb} MB）" if size_mb is not None else f"文件：{stats.get('db_path')}",
        f"总计：{c.get('works', 0)} 条作品记录 / {c.get('entities', 0)} 融合实体 / {c.get('characters', 0)} 角色档案",
        f"默认有效面(keep)：{c.get('keep_works', 0)} 条记录 / {c.get('keep_entities', 0)} 实体",
    ]
    if media_str:
        lines.append(f"媒介分布(keep)：{media_str}")
    return "\n".join(lines)
