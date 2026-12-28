"""YuriDB 只读 SQLite 连接管理与原子热重载。"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")

REQUIRED_TABLES = frozenset({
    "entities",
    "works",
    "work_tags",
    "characters",
    "works_fts",
    "characters_fts",
})


class DatabaseNotReadyError(RuntimeError):
    """数据库文件缺失或校验失败时抛出。"""


def _to_readonly_uri(db_path: Path) -> str:
    resolved = db_path.resolve()
    return f"{resolved.as_uri()}?mode=ro"


class YuriDBManager:
    """线程安全的只读 SQLite 管理器，支持在不重启插件的情况下热重载 DB 文件。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._loaded_mtime: float | None = None
        self._loaded_size: int | None = None
        self._last_error: str | None = None

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def is_ready(self) -> bool:
        with self._lock:
            return self._conn is not None

    @property
    def file_size_bytes(self) -> int | None:
        with self._lock:
            return self._loaded_size

    def set_path(self, db_path: str | Path) -> None:
        with self._lock:
            self._db_path = Path(db_path)

    def _open_and_verify(self, path: Path) -> tuple[sqlite3.Connection, float, int]:
        if not path.is_file():
            raise DatabaseNotReadyError(
                f"未找到 YuriDB 数据库文件：{path}。"
                "请先在本地构建 yuridb.sqlite 并上传至该路径，再执行 /yuri 重载。"
            )
        st = os.stat(path)
        conn = sqlite3.connect(
            _to_readonly_uri(path),
            uri=True,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 3000;")
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
            existing = {str(r[0]) for r in rows}
            missing = sorted(REQUIRED_TABLES - existing)
            if missing:
                raise DatabaseNotReadyError(
                    f"数据库缺少必要表：{', '.join(missing)}（文件可能损坏或非 YuriDB v2 SQLite 格式）"
                )
        except Exception:
            conn.close()
            raise
        return conn, st.st_mtime, st.st_size

    def load(self) -> bool:
        """尝试打开并校验数据库；失败时记录 last_error 并返回 False（不崩启动）。"""
        with self._lock:
            try:
                new_conn, mtime, size = self._open_and_verify(self._db_path)
            except Exception as exc:
                self._last_error = str(exc)
                return False
            old_conn = self._conn
            self._conn = new_conn
            self._loaded_mtime = mtime
            self._loaded_size = size
            self._last_error = None
            if old_conn is not None:
                try:
                    old_conn.close()
                except Exception:
                    pass
            return True

    def reload(self, new_path: str | Path | None = None) -> tuple[bool, str]:
        """原子热重载数据库：新文件校验成功才替换旧连接，失败保持旧连接可用。"""
        with self._lock:
            target = Path(new_path) if new_path is not None else self._db_path
            try:
                new_conn, mtime, size = self._open_and_verify(target)
            except Exception as exc:
                self._last_error = str(exc)
                return False, str(exc)
            old_conn = self._conn
            self._db_path = target
            self._conn = new_conn
            self._loaded_mtime = mtime
            self._loaded_size = size
            self._last_error = None
            if old_conn is not None:
                try:
                    old_conn.close()
                except Exception:
                    pass
            size_mb = size / (1024 * 1024)
            return True, f"已重新加载 {target.name}（{size_mb:.2f} MB）"

    def run_read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """在锁保护下执行只读查询函数。"""
        with self._lock:
            if self._conn is None:
                if not self.load():
                    raise DatabaseNotReadyError(self._last_error or "YuriDB 数据库未就绪")
            assert self._conn is not None
            return fn(self._conn)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None
