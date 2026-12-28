"""精简版 LLM 搜索与防剧透策略（适配未开启 computer_use_runtime 的 AstrBot 环境）。"""

from __future__ import annotations

COMPACT_SEARCH_STRATEGY = (
    "[YuriDB 百合作品知识库使用策略]\n"
    "当用户询问某部百合作品、想按题材/排雷找百合作品、找相似作品或查角色/CV时，"
    "优先调用 `yuri_*` 工具查实后再作答，切勿编造不存在的作品、评分或结局：\n"
    "1. 问某部具体作品 → 直接调 `yuri_get_work_detail(id_or_title=\"作品名\")`；"
    "默认不展开剧透（仅用户明确要求详细剧情/剧透时再传 `sections=[\"enrichments\"]` "
    "或 `include_spoiler=true`）。\n"
    "2. 按题材/条件/排雷找作品 → 调 `yuri_search_works`；常用规范标签："
    "校园、日常、治愈、致郁、恋爱、奇幻、科幻、悬疑、魔法少女、乐队、异世界、轻百合；"
    "排雷常用：Bad Ending(s)、致郁、猎奇、扶她、性转、伪娘、后宫、乱交、NTR、性行为描写；"
    "不确定标签名时先调 `yuri_list_tags`。\n"
    "3. 0 结果回退 → 条件过严查出 0 条时，可放宽年份/最低分或将 `match_all_tags` 改为 "
    "`false` 重试并向用户说明，但绝不放宽用户明确要求的 `exclude_tags`（排雷底线）。\n"
    "4. 查“像《xxx》一样的作品” → 调 `yuri_recommend_similar`；"
    "查角色/声优/生日 → 调 `yuri_search_characters`；"
    "只记得模糊剧情/人设片段找作品名 → 提炼关键线索调 `yuri_fuzzy_find`，不确定时反问 1~2 个辨别特征。\n"
    "5. 群聊输出规范：回复简明易读（推荐 3~5 部、每部 1~2 行亮点）；"
    "遇到 `Bad Ending(s)` 等标签仅作预警，不剧透具体情节。\n"
)
