# AGENTS.md

AstrBot 插件：YuriDB 百合作品知识库（v0.3.0）。`main.py` 为薄入口（继承 `Star`），纯业务逻辑在 `yuridb/`，WebUI 前端在 `pages/yuridb/`，内置 Skill 在 `skills/yuridb-search/SKILL.md`。

## 常用命令（PowerShell，仓库根目录）

```powershell
# 运行全部单元测试（零 astrbot 依赖）
python -m pytest tests -v

# 代码规范检查
ruff check main.py yuridb scripts tests

# 本地 PC 离线构建全量 yuridb.sqlite（切勿在树莓派 SD 卡上跑）
python scripts/build_yuridb_offline.py fetch-live --sources bangumi_api,vndb,anilist,yca -o dist/yuridb.sqlite --gzip

# 本地 PC 离线构建 CF @cf/baai/bge-m3 float16 模糊向量索引
$env:EMBED_API_BASE = "https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/v1"
$env:EMBED_API_KEY  = "<CF_API_TOKEN>"
python scripts/build_embeddings_cf.py --db dist/yuridb.sqlite --model @cf/baai/bge-m3
```

## 关键架构与约定

- **树莓派轻量化原则**：运行时零新增 pip 依赖；主库 `yuridb.sqlite` 严格以 `mode=ro` 只读挂载；模糊向量采用 `numpy` `float16` 只读 `mmap`（不占死内存、0 Swap 安全）；WebUI 为原生单页 HTML/JS，通过 `context.register_web_api` 挂载在 AstrBot 同端口。
- **不入 Git 的文件**：`dist/`、`*.sqlite(.gz)`、`*.npy`、`embeddings_meta.json`、`aliases.json`、`access.json`、`custom_works.json`、`strategy_override.txt` 均在 `.gitignore` 中，绝不提交个人凭据或大体积二进制数据。
- **版本号同步**：`metadata.yaml` / `pyproject.toml` / `yuridb/__init__.py` / `README.md`。
