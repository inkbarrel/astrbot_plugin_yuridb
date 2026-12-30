---
name: yuridb-search
description: Use when users ask about a specific Yuri/GL anime, manga, visual novel, light novel, or game, want recommendations with tags or trigger-warning exclusions (排雷), ask for similar works, or look up Yuri characters and voice actors (CV) in YuriDB.
---

# YuriDB 百合作品知识库检索策略

本技能用于指导 Agent 准确调用 `yuri_*` 工具查询本地只读 YuriDB 数据库，避免编造不存在的作品、评分、角色或结局。

## 一、工具选择路由

1. **询问某部具体作品或社区简称**（“《xxx》讲什么的 / 评价一下周次 / 魔裁有没有雷 / 是不是 BE”）
   - 先调用 `yuri_get_work_detail(id_or_title="作品名")`（若命中 YuriPond 精标库会自动附带女性含量、争议设定、官中与 AI 排雷卡），遇到不认识的 2~4 字疑似二次元简称也先查证，不要直接回答不知道。
   - 若库内未收录或用户想了解最新口碑/连载动态，再调 1 次联网搜索补充。
   - 返回 `status="ambiguous"` 时，简明列出候选作品（含媒介与年份）让用户确认，或根据上下文选择最匹配的一项用 `entity_id` 再查。
   - **防剧透原则**：默认只请求 `sections=["meta", "summary", "tags"]`（或加 `"characters"` 且 `include_spoiler=false`）。只有用户**明确要求剧透或详细剧情梗概**时，才追加 `sections=["enrichments"]` 或设置 `include_spoiler=true`。
2. **找百合游戏/VN 或严格人工排雷**（“推几部全女、官中、无争议雷点、无 AI 绘画、好评如潮的国产/Steam 百合游戏”）
   - 优先调用 `yuri_filter_yuripond(...)`（YuriPond 百合池 29 维度人工精标数据，精确过滤女性含量/百合性质/官中/价格/评价/争议设定/AI 绘画配音/NTR/后宫等）。
3. **按条件/题材/排雷查找动画、漫画、轻小说等跨媒介作品**（“推几部校园治愈漫画，不要 BE / 不要猎奇”）
   - 调用 `yuri_search_works(...)`（推荐纯百作品时建议传 `yuri_confidence=["high"]`）。
   - 多条件筛选默认 `match_all_tags=true`（同时满足全部标签）。
   - 如果不确定某个细分题材在库里的规范写法，先调 `yuri_list_tags(prefix=...)` 核对，再执行检索。
4. **找类似作品**（“看完《xxx》还想看类似的”）
   - 调用 `yuri_recommend_similar(id_or_title="作品名", same_media_only=...)`，若用户提了避雷词一并传入 `exclude_tags`。
5. **查角色 / CV / 生日**（“某角色出自哪部 / 某声优配过哪些百合作品 / 某天生日的角色”）
   - 调用 `yuri_search_characters(...)`（已自动融合 YuriPond 中文角色与中/日 CV；部分海外动画角色仅收录日文/英文原名，中文搜不到时可改用日文或罗马音）。
6. **模糊剧情/名场面寻作、冷门日文新作**
   - **第 1 轮直接调用当前已启用的联网搜索工具**（如 Google/SerpApi），**不要先拿剧情长句反复刷 `yuri_search_works`**！
   - 搜冷门日漫/日轻时**不要在关键词里加“推荐”**，中文未命中时优先改用日文核心设定词（支持时传 `country="jp", search_lang="ja"`）；找到具体作品名后再可选调用 1 次 `yuri_get_work_detail` 补齐评分与排雷预警。
   - **防死循环预算**：单轮问答中本地库 + 联网搜索合计最多调用 3~4 次（最多 2~3 回合），仍未命中时如实说明并向用户反问 1~2 个辨别特征，切勿反复刷标签或误调不相关下载器工具。

## 二、常见群聊黑话 → 参数映射

| 群友表达 | 映射参数 |
| :--- | :--- |
| 动画 / 番剧 | `media_type="anime"` |
| 漫画 | `media_type="manga"` |
| Galgame / 视觉小说 / 橘游 | `media_type="vn"` |
| 轻小说 / 小说 | `media_type="light_novel"` |
| 国产 / 国 gal | `region="CN"` |
| 纯百 / 高纯度 | `yuri_confidence=["high"]` |
| 甜饼 / 轻松 / 日常 | `tags=["日常", "治愈"]` |
| 不要刀 / 不要 BE / 纯甜 | `exclude_tags=["Bad Ending(s)", "致郁"]` |
| 常见排雷词 | `exclude_tags` 加入对应规范词：`猎奇`、`扶她`、`性转`、`伪娘`、`后宫`、`乱交`、`NTR`、`性行为描写`、`触手`、`里番`、`拔作`、`Bloody Scenes` |
| 校园 / 女校 / 魔法少女 / 乐队 / 悬疑 / 科幻 / 奇幻 / 异世界 / 轻百合 | 直接作为 `tags` 规范词传入 |

## 三、0 结果回退策略（关键）

当 `yuri_search_works` 返回 `total == 0` 时，按以下顺序放宽重试（最多重试 1~2 次），并在最终回复里告知用户放宽了哪一项：
1. 先放宽非核心软约束：`year_min`/`year_max` 或 `min_score`；
2. 若传了多个 `tags`，将 `match_all_tags` 改为 `false`（从“全部命中”放宽为“任一命中”）；
3. 若指定了 `yuri_confidence=["high"]`，可放宽为 `["high", "medium"]`；
4. **硬底线：绝对禁止放宽或删除用户明确指定的 `exclude_tags`（排雷/排除条件）**。若守住排雷条件后依然无结果，如实告知未找到匹配作品。

## 四、群聊回复规范

- 推荐类问题默认展示 **3~5 部**最契合的作品，每部用 1~2 行写出亮点、年份/媒介/评分（10 分制）与核心标签，避免刷屏。
- 遇到 `spoiler_warnings`（如 `含 Bad Ending(s) 标注`），务必做轻度预警，但**不要剧透具体死亡/分手等情节**。
- 工具查不到的内容直接说明库内暂未收录，切勿凭记忆瞎编。
