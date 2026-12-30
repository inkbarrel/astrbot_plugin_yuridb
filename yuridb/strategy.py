"""精简版 LLM 搜索与防剧透策略（适配未开启 computer_use_runtime 的 AstrBot 环境）。"""

from __future__ import annotations

COMPACT_SEARCH_STRATEGY = (
    "[YuriDB + YuriPond 百合知识库与联网协同策略]\n"
    "请严格按任务类型选对工具、尽量 1~2 轮出结果，切勿编造作品、评分或结局：\n"
    "1. 问具体百合作品或社区简称 → 先调 1 次 `yuri_get_work_detail(id_or_title=\"作品名\")` 查实"
    "（已自动合并 YuriPond 精标排雷卡），"
    "不要未经查证直接说不知道！常见简称：周次、魔裁/魔审、恋死、小蓝鸟、恋人不行、我推恶役、安岛、终将、水魔、摇曳百合"
    "（遇不认识的 2~4 字疑似二次元简称被要求评价/介绍时也先查 1 次）。库内无收录或需最新评价时，再补 1 次联网搜索。\n"
    "2. 找百合游戏/VN 或需严格人工排雷（全女/主要角色全女、真百爱情/轻百、官中、国产、免费、"
    "Steam好评、无争议设定、无AI绘画/配音、NTR/后宫/骨科排雷）"
    "→ 优先调 `yuri_filter_yuripond`（人工 29 维度精标，零幻觉）。\n"
    "3. 找动画/漫画/轻小说或跨媒介条件筛选 → 调 `yuri_search_works`（默认推荐纯百传 `yuri_confidence=[\"high\"]`）；"
    "0 结果可放宽年份/最低分或设 `match_all_tags=false`，但绝不放宽 `exclude_tags`。"
    "找相似作调 `yuri_recommend_similar`；查角色/CV/生日调 `yuri_search_characters`。\n"
    "4. 模糊剧情/名场面寻作、冷门日文新作 → **第 1 轮直接调当前已启用的联网搜索工具**，"
    "不要先拿剧情长句反复刷 `yuri_search_works`！"
    "搜冷门日漫/日轻时切勿加“推荐”二字；中文未命中时优先改用日文核心设定词"
    "（支持时传 `country=\"jp\", search_lang=\"ja\"`）。确定作品名后再可选调 1 次 `yuri_get_work_detail` 做防雷核对；"
    "不要乱调 `suwayomi_*` 或 `search_media`。\n"
    "5. 效率与群聊规范：单轮问答所有工具合计最多调用 3~4 次（最多 2~3 回合），避免反复尝试浪费时间；"
    "默认不剧透（BE/争议设定仅作预警），推荐 3~5 部、简明易读。\n"
)
