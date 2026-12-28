"""轻量本地状态存储：作品简称别名表、群聊白名单、自定义补充条目与策略覆写。

所有文件均存放在 plugin_data 下的轻量 JSON 中，仅在保存时原子写入，不改动只读主库 yuridb.sqlite。
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any

# 内置百合社区高频简称表（已按当前 yuridb.sqlite 库内真实译名核验）
DEFAULT_TITLE_ALIASES: dict[str, str] = {
    # 用户确认/修订的核心简称
    "周次": "我买下了与她的每周密会",
    "周次买下": "我买下了与她的每周密会",
    "买同班": "我买下了与她的每周密会",
    "恋人不行": "我们不可能成为恋人！绝对不行。 (※似乎可行？)",
    "恋不行": "我们不可能成为恋人！绝对不行。 (※似乎可行？)",
    "私恋": "我们不可能成为恋人！绝对不行。 (※似乎可行？)",
    "不恋": "我们不可能成为恋人！绝对不行。 (※似乎可行？)",
    "无法成为恋人": "我们不可能成为恋人！绝对不行。 (※似乎可行？)",
    "我推恶役": "我的推是坏人大小姐。",
    "我推反派": "我的推是坏人大小姐。",
    "我推坏人": "我的推是坏人大小姐。",
    "恋死": "与你相恋到生命尽头",
    "恋尽": "与你相恋到生命尽头",
    "魔裁": "魔法少女的魔女审判",
    "魔审": "魔法少女的魔女审判",
    "小蓝鸟": "莉兹与青鸟",
    "青鸟": "莉兹与青鸟",
    # 近年社区高频简称
    "安岛": "安达与岛村",
    "终将": "终将成为你",
    "绿百合": "在意的人不是他",
    "憧魔": "梦想成为魔法少女",
    "魔憧": "梦想成为魔法少女",
    "转天": "转生王女与天才千金的魔法革命",
    "百乃工": "我的百合乃工作是也！",
    "百合工": "我的百合乃工作是也！",
    "恋语": "恋语轻唱",
    "孤独的她": "无法拒绝孤单女孩",
    "坏女孩": "BAD GIRL不良少女",
    "蓝花": "青之花",
    "柑橘": "柑橘味香气",
    "百合灵": "屋上的百合灵",
    "花吻": "花吻在上",
    "一生推": "一生推不如一生恋",
    "推恋": "一生推不如一生恋",
    "魔圆": "魔法少女小圆",
    "小圆": "魔法少女小圆",
    "少歌": "少女☆歌剧",
    "孤摇": "孤独摇滚！",
    "母鸡卡": "BanG Dream! Ave Mujica",
    "gbc": "少女乐队的呐喊",
    "水魔": "水星的魔女",
    "蒜": "莉可丽丝",
    "京吹": "吹响吧！上低音号",
    "魔旅": "魔女之旅",
    "百合熊": "百合熊风暴",
    "熊岚": "百合熊风暴",
    "少终": "少女终末旅行",
}

DEFAULT_ACCESS_CONFIG: dict[str, Any] = {
    "mode": "all",  # "all" | "whitelist" | "blacklist"
    "groups": [],
    "allow_private": True,
    "scope_commands": True,
    "scope_llm": True,
}


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_json_or_default(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _strip_title_brackets(text: str) -> str:
    s = (text or "").strip()
    if len(s) >= 2 and ((s[0] == "《" and s[-1] == "》") or (s[0] == "「" and s[-1] == "」")):
        s = s[1:-1].strip()
    return s


class YuriStateStore:
    """线程安全的插件扩展状态管理（简称表 / 群聊白名单 / 自定义条目 / 策略覆写）。"""

    def __init__(self, data_dir: str | Path) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._aliases_path = self._dir / "aliases.json"
        self._access_path = self._dir / "access.json"
        self._custom_path = self._dir / "custom_works.json"
        self._strategy_path = self._dir / "strategy_override.txt"

        self._custom_aliases: dict[str, str] = {}
        self._disabled_aliases: set[str] = set()
        self._access: dict[str, Any] = dict(DEFAULT_ACCESS_CONFIG)
        self._custom_works: list[dict[str, Any]] = []
        self._strategy_override: str = ""
        self.reload()

    @property
    def data_dir(self) -> Path:
        return self._dir

    def reload(self) -> None:
        with self._lock:
            raw_a = _load_json_or_default(self._aliases_path, {})
            if isinstance(raw_a, dict):
                ov = raw_a.get("overrides") if isinstance(raw_a.get("overrides"), dict) else {}
                self._custom_aliases = {
                    str(k).strip(): str(v).strip()
                    for k, v in ov.items()
                    if str(k).strip() and str(v).strip()
                }
                dis = raw_a.get("disabled") if isinstance(raw_a.get("disabled"), list) else []
                self._disabled_aliases = {str(x).strip().lower() for x in dis if str(x).strip()}

            raw_acc = _load_json_or_default(self._access_path, {})
            acc = dict(DEFAULT_ACCESS_CONFIG)
            if isinstance(raw_acc, dict):
                mode = str(raw_acc.get("mode") or "all").strip().lower()
                acc["mode"] = mode if mode in {"all", "whitelist", "blacklist"} else "all"
                raw_groups = raw_acc.get("groups") if isinstance(raw_acc.get("groups"), list) else []
                acc["groups"] = list(dict.fromkeys(str(g).strip() for g in raw_groups if str(g).strip()))
                acc["allow_private"] = bool(raw_acc.get("allow_private", True))
                acc["scope_commands"] = bool(raw_acc.get("scope_commands", True))
                acc["scope_llm"] = bool(raw_acc.get("scope_llm", True))
            self._access = acc

            raw_cw = _load_json_or_default(self._custom_path, [])
            self._custom_works = (
                [x for x in raw_cw if isinstance(x, dict) and x.get("title")]
                if isinstance(raw_cw, list)
                else []
            )

            if self._strategy_path.is_file():
                self._strategy_override = self._strategy_path.read_text(encoding="utf-8").strip()
            else:
                self._strategy_override = ""

    # ---- 1. 简称别名表 ----

    def get_effective_aliases(self) -> dict[str, str]:
        with self._lock:
            merged: dict[str, str] = {}
            for k, v in DEFAULT_TITLE_ALIASES.items():
                if k.lower() not in self._disabled_aliases:
                    merged[k] = v
            merged.update(self._custom_aliases)
            return merged

    def list_aliases_detail(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for k, v in self._custom_aliases.items():
                out.append({"alias": k, "target": v, "builtin": k in DEFAULT_TITLE_ALIASES, "custom": True})
                seen.add(k.lower())
            for k, v in DEFAULT_TITLE_ALIASES.items():
                if k.lower() in seen or k.lower() in self._disabled_aliases:
                    continue
                out.append({"alias": k, "target": v, "builtin": True, "custom": False})
            return out

    def resolve_title_alias(self, raw: str | None) -> str:
        """把作品简称解析为标准查询标题；未命中简称时返回去书名号后的原词。"""
        cleaned = _strip_title_brackets(raw or "")
        if not cleaned:
            return ""
        low = cleaned.lower()
        with self._lock:
            for k, v in self._custom_aliases.items():
                if k.lower() == low:
                    return v
            if low not in self._disabled_aliases:
                for k, v in DEFAULT_TITLE_ALIASES.items():
                    if k.lower() == low:
                        return v
        return cleaned

    def set_alias(self, alias: str, target: str) -> dict[str, str]:
        k = _strip_title_brackets(alias)
        v = _strip_title_brackets(target)
        if not k or not v:
            raise ValueError("简称和目标作品名均不能为空")
        with self._lock:
            self._disabled_aliases.discard(k.lower())
            # 覆盖已有同小写 key
            for old_k in list(self._custom_aliases.keys()):
                if old_k.lower() == k.lower() and old_k != k:
                    self._custom_aliases.pop(old_k, None)
            self._custom_aliases[k] = v
            self._save_aliases_locked()
        return {"alias": k, "target": v}

    def delete_alias(self, alias: str) -> bool:
        k = _strip_title_brackets(alias)
        if not k:
            return False
        low = k.lower()
        with self._lock:
            removed = False
            for old_k in list(self._custom_aliases.keys()):
                if old_k.lower() == low:
                    self._custom_aliases.pop(old_k, None)
                    removed = True
            if any(dk.lower() == low for dk in DEFAULT_TITLE_ALIASES):
                self._disabled_aliases.add(low)
                removed = True
            if removed:
                self._save_aliases_locked()
            return removed

    def _save_aliases_locked(self) -> None:
        _atomic_write_json(
            self._aliases_path,
            {
                "overrides": self._custom_aliases,
                "disabled": sorted(self._disabled_aliases),
            },
        )

    # ---- 2. 群聊白名单/黑名单 ----

    def get_access_config(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self._access,
                "groups": list(self._access.get("groups") or []),
            }

    def update_access_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            mode = str(payload.get("mode", self._access["mode"])).strip().lower()
            if mode not in {"all", "whitelist", "blacklist"}:
                raise ValueError("mode 必须为 all / whitelist / blacklist")
            groups = payload.get("groups", self._access["groups"])
            if isinstance(groups, str):
                groups = [x.strip() for x in re.split(r"[\s,，、;；]+", groups) if x.strip()]
            elif not isinstance(groups, list):
                raise ValueError("groups 必须为群号列表")
            clean_groups = list(dict.fromkeys(str(g).strip() for g in groups if str(g).strip()))
            self._access = {
                "mode": mode,
                "groups": clean_groups,
                "allow_private": bool(payload.get("allow_private", self._access["allow_private"])),
                "scope_commands": bool(payload.get("scope_commands", self._access["scope_commands"])),
                "scope_llm": bool(payload.get("scope_llm", self._access["scope_llm"])),
            }
            _atomic_write_json(self._access_path, self._access)
            return self.get_access_config()

    def is_session_allowed(
        self,
        *,
        group_id: str | None = None,
        unified_msg_origin: str | None = None,
        is_private: bool = False,
        channel: str = "llm",
    ) -> bool:
        """检查当前群聊/私聊是否在允许范围内。channel 为 'llm' 或 'command'。"""
        with self._lock:
            acc = self._access
            if channel == "llm" and not acc["scope_llm"]:
                return True
            if channel == "command" and not acc["scope_commands"]:
                return True
            if is_private or (not group_id and not unified_msg_origin):
                return bool(acc["allow_private"])

            mode = acc["mode"]
            if mode == "all":
                return True
            groups = set(acc["groups"])
            candidates = {x for x in (str(group_id or "").strip(), str(unified_msg_origin or "").strip()) if x}
            matched = bool(candidates & groups)
            if mode == "whitelist":
                return matched
            if mode == "blacklist":
                return not matched
            return True

    # ---- 3. 自定义补充条目 ----

    def list_custom_works(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(w) for w in self._custom_works]

    def upsert_custom_work(self, item: dict[str, Any]) -> dict[str, Any]:
        title = str(item.get("title") or "").strip()
        if not title:
            raise ValueError("作品标题 title 不能为空")
        raw_id = str(item.get("id") or "").strip()
        if not raw_id:
            slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", title).strip("_")[:40] or "work"
            raw_id = f"custom:{slug}"
        if not raw_id.startswith("custom:"):
            raw_id = f"custom:{raw_id}"

        def _str_list(v: Any) -> list[str]:
            if isinstance(v, list):
                return [str(x).strip() for x in v if str(x).strip()]
            if isinstance(v, str):
                return [x.strip() for x in re.split(r"[,，、/\n]+", v) if x.strip()]
            return []

        year_val = item.get("year")
        try:
            year = int(year_val) if year_val not in (None, "") else None
        except (TypeError, ValueError):
            year = None

        score_val = item.get("score")
        try:
            score = float(score_val) if score_val not in (None, "") else None
        except (TypeError, ValueError):
            score = None

        record: dict[str, Any] = {
            "id": raw_id,
            "entity_id": raw_id,
            "source": "custom",
            "title": title,
            "title_original": str(item.get("title_original") or "").strip() or None,
            "title_en": str(item.get("title_en") or "").strip() or None,
            "media_type": str(item.get("media_type") or "anime").strip() or "anime",
            "region": str(item.get("region") or "").strip() or None,
            "year": year,
            "score": score,
            "yuri_confidence": str(item.get("yuri_confidence") or "high").strip().lower(),
            "tags": _str_list(item.get("tags")),
            "ending_tags": _str_list(item.get("ending_tags")),
            "description": str(item.get("description") or "").strip() or None,
            "urls": _str_list(item.get("urls")),
        }
        with self._lock:
            self._custom_works = [w for w in self._custom_works if w.get("id") != raw_id]
            self._custom_works.insert(0, record)
            _atomic_write_json(self._custom_path, self._custom_works)
        return record

    def delete_custom_work(self, work_id: str) -> bool:
        with self._lock:
            before = len(self._custom_works)
            self._custom_works = [w for w in self._custom_works if w.get("id") != work_id]
            if len(self._custom_works) < before:
                _atomic_write_json(self._custom_path, self._custom_works)
                return True
            return False

    # ---- 4. 策略提示词覆写 ----

    def get_strategy_override(self) -> str:
        with self._lock:
            return self._strategy_override

    def set_strategy_override(self, text: str) -> str:
        cleaned = (text or "").strip()
        with self._lock:
            self._strategy_override = cleaned
            if cleaned:
                tmp = self._strategy_path.with_suffix(".txt.tmp")
                tmp.write_text(cleaned, encoding="utf-8")
                os.replace(tmp, self._strategy_path)
            elif self._strategy_path.is_file():
                self._strategy_path.unlink()
            return self._strategy_override
