# 🌸 YuriDB 百合作品知识库插件（v0.3.0）

基于 [Akarin-qwq/YuriDB](https://github.com/Akarin-qwq/YuriDB) 的 **AstrBot** 本地只读百合作品知识库插件（SQLite + FTS5 + CF 向量模糊寻作 + 内置 WebUI）。专为树莓派等轻量远程主机设计：运行时**零额外 pip 依赖**、**零本地推理模型**、**只读 `mmap` 不伤 SD 卡**。

## ✨ 功能一览

### 1. 自然语言对话（6 个 LLM 工具 + 内置 Skill 策略）
- `yuri_search_works`：按关键词、媒介、地区、年份、10 分制评分、百合纯度、包含标签与**跨源实体级严格排雷（`exclude_tags`，含多变体 `-BE` 展开）**检索作品
- `yuri_get_work_detail`：按 `entity_id` / `work_id` / 中日英作品名 / **社区简称**直查详情，默认防剧透
- `yuri_fuzzy_find`（v0.3）：基于 **Cloudflare Workers AI (`@cf/baai/bge-m3`) + 本地 `float16` `mmap` 向量 + `jieba` 关键词 RRF 融合**，凭模糊剧情/人设描述反查作品名
- `yuri_recommend_similar`：基于加权标签相似度的同类作品推荐（支持排雷）
- `yuri_search_characters`：按角色名、声优（CV）、角色定位、百合明确度/双向性或生日（`MM-DD`）反查出处
- `yuri_list_tags`：查询库内真实存在的规范化标签词表

### 2. 免 Token 群聊快捷指令
- `/yuri 查 <作品名|简称|ID>`：支持 `周次` / `恋人不行` / `我推恶役` / `恋死` / `魔裁` / `小蓝鸟` 等高频简称
- `/yuri 找 <条件...>`：例如 `/yuri 找 漫画 校园 治愈 -BE -猎奇 2020+ 8分+`
- `/yuri 模糊 <剧情或人设描述>`：凭模糊记忆反查作品名
- `/yuri 相似 <作品名|简称|ID>`：找标签风格相近的作品
- `/yuri 角色 <角色名|CV|MM-DD>`：查角色、声优或同日生日
- `/yuri 状态`、`/yuri 重载`（管理员）、`/yuri 帮助`

### 3. AstrBot 原生认证 WebUI（`pages/yuridb/`）
直接挂载在 AstrBot 后台同端口，零额外端口与前端构建，支持：
- 📊 数据库与模糊向量总览 + 网页拖拽上传 `.sqlite.gz` / `.npy` 一键原子热重载
- 🏷️ 作品简称别名词典在线增删改与试查预览
- 🛡️ 群聊白名单 / 黑名单与私聊/指令/LLM 作用域管控（非白名单群跳过策略注入省 Token）
- 🔍 多维筛选、排雷与模糊寻作调试台（可看耗时与原始 JSON）
- ✍️ 自定义补充条目（独立 JSON 覆盖层，更新主库不被冲掉）
- ⚙️ 插件配置与检索策略提示词在线编辑

---

## 📦 离线构建数据库与 CF 模糊向量（在本地 PC 运行）

```powershell
# 1. 构建全量 yuridb.sqlite（支持 Bangumi API / VNDB / AniList / YCA）
python scripts/build_yuridb_offline.py fetch-live --sources bangumi_api,vndb,anilist,yca -o dist/yuridb.sqlite --gzip

# 2. 用与 AstrBot 相同的 Cloudflare Workers AI 嵌入模型构建 float16 模糊向量（~14.6 MB）
$env:EMBED_API_BASE = "https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/v1"
$env:EMBED_API_KEY  = "<CF_API_TOKEN>"
python scripts/build_embeddings_cf.py --db dist/yuridb.sqlite --model @cf/baai/bge-m3
```

---

## 🛠️ 本地测试

```powershell
pytest tests -v
ruff check main.py yuridb scripts tests
```
