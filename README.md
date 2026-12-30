# 🌸 YuriDB + YuriPond 百合作品知识库插件（v0.4.0）

基于 [Akarin-qwq/YuriDB](https://github.com/Akarin-qwq/YuriDB) 与 [YuriPond 百合池](https://yuripond.com) 的 **AstrBot** 本地只读百合作品知识库插件（SQLite + FTS5 + 29 维度人工精标排雷库 + 联网协同策略 + 内置 WebUI）。专为树莓派等轻量远程主机设计：运行时**零额外 pip 依赖**、**零本地推理模型**、**只读低内存不伤 SD 卡**。

## ✨ 功能一览

### 1. 自然语言对话（6 个高精准 LLM 工具 + 联网协同防死循环策略）
- `yuri_filter_yuripond`（v0.4）：基于 **YuriPond 百合池 29 维度人工精标库**，按女性含量（全女/主要角色全女）、百合性质（爱情/情感羁绊）、官中、国产/海外、Steam 好评、免费、配音语言/密度筛选百合游戏/VN，并严格排除争议设定（扶她/跨性别/有毒关系/ABO）、AI 绘画/AI 配音与敏感关系（NTR/后宫/骨科等）
- `yuri_search_works`：跨媒介（动画/漫画/VN/轻小说/游戏）按标签、年份、贝叶斯加权评分与跨源实体级严格排雷（含多变体 `-BE` 展开与默认重口 R18 过滤）检索作品
- `yuri_get_work_detail`：按 `entity_id` / `work_id` / 中日英作品名 / **社区简称**直查详情，自动融合 YuriPond 精标排雷卡，默认防剧透
- `yuri_recommend_similar`：基于加权标签相似度的同类作品推荐（支持排雷）
- `yuri_search_characters`：按角色名、声优（CV）或生日（`MM-DD`）反查出处（自动融合 YuriPond 1,300+ 中文角色与 848+ 中/日 CV）
- `yuri_list_tags`：查询库内真实存在的规范化标签词表
- *(可选 `yuri_fuzzy_find`：默认关闭向 LLM 暴露，模糊剧情寻作优先协同 SerpApi/Google 联网搜索；手动 `/yuri 模糊` 与 WebUI 仍可用)*

### 2. 免 Token 群聊快捷指令
- `/yuri 查 <作品名|简称|ID>`：支持 `周次` / `恋人不行` / `我推恶役` / `恋死` / `魔裁` / `小蓝鸟` 等高频简称，自动附带百合池精标排雷卡
- `/yuri 游 <条件...>`（v0.4）：YuriPond 人工精标排雷找游戏，例：`/yuri 游 全女 官中 免费 好评如潮 -AI -NTR`
- `/yuri 找 <条件...>`：跨媒介筛选，例：`/yuri 找 漫画 校园 治愈 -BE -猎奇 2020+ 8分+`
- `/yuri 相似 <作品名|简称|ID>`：找标签风格相近的作品
- `/yuri 角色 <角色名|CV|MM-DD>`：查角色、声优或同日生日
- `/yuri 同步百合池`（管理员）：树莓派 1 秒直接在线同步 `yuripond.com` 最新 640 KB 数据并原子热重载
- `/yuri 状态`、`/yuri 重载`（管理员）、`/yuri 帮助`

### 3. AstrBot 原生认证 WebUI（`pages/yuridb/`）
直接挂载在 AstrBot 后台同端口，零额外端口与前端构建，支持：
- 📊 YuriDB 主库 + 🪷 YuriPond 百合池排雷库总览 + **一键在线同步百合池官网** + 网页上传 `.sqlite.gz` 热重载
- 🔍 百合池 29 维度精标排雷调试台 & YuriDB 跨媒介检索调试台
- 🏷️ 作品简称别名词典在线增删改与试查预览
- 🛡️ 群聊白名单 / 黑名单与私聊/指令/LLM 作用域管控（非白名单群跳过策略注入省 Token）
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
