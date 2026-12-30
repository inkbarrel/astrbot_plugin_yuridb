"""离线同步并构建 YuriPond（百合池 yuripond.com）29 维度人工精标排雷库 `dist/yuripond.sqlite`。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from yuridb.yuripond import YURIPOND_HOMEPAGE, sync_yuripond_online  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="从 yuripond.com 同步构建 yuripond.sqlite")
    parser.add_argument(
        "--output",
        default=str(ROOT / "dist" / "yuripond.sqlite"),
        help="输出 SQLite 路径（默认 dist/yuripond.sqlite）",
    )
    parser.add_argument("--url", default=YURIPOND_HOMEPAGE, help="YuriPond 首页地址")
    parser.add_argument("--timeout", type=int, default=25, help="HTTP 超时秒数")
    args = parser.parse_args()

    stats = sync_yuripond_online(args.output, homepage_url=args.url, timeout=args.timeout)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
