"""SQLite 索引层。

结构：libraries -> series -> books -> progress。
所有写入走短连接 + WAL，扫描线程与请求线程互不阻塞。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Iterator

from . import config

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL DEFAULT 'comic',
    options TEXT NOT NULL DEFAULT '{}',
    last_scan REAL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library_id INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sort_name TEXT NOT NULL,
    dir_path TEXT NOT NULL UNIQUE,
    dir_hint TEXT,
    cover_file TEXT,
    book_count INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    writer TEXT,
    genre TEXT,
    year TEXT,
    oneshot INTEGER NOT NULL DEFAULT 0,
    custom_name TEXT,
    remark TEXT,
    hidden INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    sort_name TEXT NOT NULL,
    file_path TEXT NOT NULL UNIQUE,
    format TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    volume TEXT,
    chapter TEXT,
    volume_sort REAL NOT NULL DEFAULT -100000,
    chapter_sort REAL NOT NULL DEFAULT -100000,
    is_special INTEGER NOT NULL DEFAULT 0,
    metadata TEXT NOT NULL DEFAULT '{}',
    modified REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    book_id INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    started REAL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_series_library ON series(library_id);
CREATE INDEX IF NOT EXISTS idx_series_sort ON series(sort_name);
CREATE INDEX IF NOT EXISTS idx_books_series ON books(series_id);
CREATE INDEX IF NOT EXISTS idx_books_sort ON books(series_id, volume_sort, chapter_sort);
CREATE TABLE IF NOT EXISTS favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    cover TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created REAL NOT NULL,
    UNIQUE(kind, ref)
);
CREATE INDEX IF NOT EXISTS idx_favorites_kind ON favorites(kind, created DESC);
"""


def _purge_rebuildable_cache() -> None:
    """数据库写入失败时尝试清理可重建的缓存，缓解磁盘写满导致的无法打开数据库。"""
    for folder in (os.path.join(config.CACHE_DIR, "network"), config.CACHE_DIR):
        if not os.path.isdir(folder):
            continue
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass


def _open() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
    except Exception:
        conn.close()
        raise
    return conn


def connect() -> sqlite3.Connection:
    try:
        return _open()
    except sqlite3.OperationalError:
        # 数据目录被卸载 / 删除，或磁盘写满：重建目录并清理缓存后重试一次
        config.ensure_dirs()
        _purge_rebuildable_cache()
        return _open()


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# 旧版本数据库文件名；首次启动时自动改名，避免升级后书库索引丢失
LEGACY_DB_NAME = "mangabox.db"


def _adopt_legacy_db() -> None:
    """把旧数据库文件改名成新名字（一次性，旧文件不存在时什么也不做）。"""
    legacy = os.path.join(config.DATA_DIR, LEGACY_DB_NAME)
    if not os.path.isfile(legacy) or os.path.exists(config.DB_PATH):
        return
    try:
        for suffix in ("", "-wal", "-shm"):
            src = legacy + suffix
            if os.path.exists(src):
                os.replace(src, config.DB_PATH + suffix)
        print(f"[db] 已接管旧数据库 {LEGACY_DB_NAME} -> {os.path.basename(config.DB_PATH)}")
    except OSError as exc:
        print(f"[db] 旧数据库改名失败（可手动改名）：{exc}")


# 书库类型改名：旧值的 comic 是「美漫」，新值改用 western；旧的 manga 改为 comic
LEGACY_TYPE_MAP = {"manga": "comic", "comic": "western"}

# 旧媒体目录 → 新目录。旧的单目录挂载已移除，首次启动时把库路径整体搬到新位置，
# 系列目录、单行本路径跟着同一个前缀替换，书库不会因此失效。
LEGACY_PATH_MAP = {
    "/manga": "/comic",
    "/manga/漫画": "/comic",
    "/manga/写真": "/photo",
}
SCHEMA_VERSION = 3


def _rewrite_prefix(conn: sqlite3.Connection, old: str, new: str) -> None:
    """把 old 目录下的所有路径前缀换成 new（系列目录、单行本、封面）。"""
    offset = len(old) + 1
    conn.execute(
        "UPDATE series SET dir_path = ? || substr(dir_path, ?) WHERE dir_path LIKE ?",
        (new, offset, old + "/%"),
    )
    conn.execute(
        "UPDATE books SET file_path = ? || substr(file_path, ?) WHERE file_path LIKE ?",
        (new, offset, old + "/%"),
    )
    conn.execute(
        "UPDATE series SET cover_file = ? || substr(cover_file, ?) WHERE cover_file LIKE ?",
        (new, offset, old + "/%"),
    )


def _migrate_legacy_paths(conn: sqlite3.Connection) -> None:
    """把旧的 /manga/… 书库搬到 /comic、/photo（只处理已知的几种布局）。"""
    for row in conn.execute("SELECT id, path FROM libraries").fetchall():
        old = (row["path"] or "").rstrip("/") or "/"
        new = LEGACY_PATH_MAP.get(old)
        if not new or new == old:
            continue
        if not os.path.isdir(new):
            continue
        clash = conn.execute("SELECT id FROM libraries WHERE path=? AND id<>?", (new, row["id"])).fetchone()
        if clash:
            print(f"[db] 跳过路径迁移 {old}（{new} 已存在其它书库）")
            continue
        conn.execute("UPDATE libraries SET path=? WHERE id=?", (new, row["id"]))
        _rewrite_prefix(conn, old, new)
        print(f"[db] 书库路径迁移 {old} -> {new}")


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """一次性迁移（用 user_version 做版本标记，跑过就不再跑）。"""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    if version < 2:
        # 用 CASE 一次映射完成，避免连环 UPDATE 把刚改过的值再改一遍
        cases = " ".join("WHEN ? THEN ?" for _ in LEGACY_TYPE_MAP)
        params: list[str] = []
        for old, new in LEGACY_TYPE_MAP.items():
            params.extend([old, new])
        conn.execute(
            f"UPDATE libraries SET type = CASE type {cases} ELSE type END WHERE type IN ({','.join('?' for _ in LEGACY_TYPE_MAP)})",
            params + list(LEGACY_TYPE_MAP.keys()),
        )
    if version < 3:
        _migrate_legacy_paths(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def init_db() -> None:
    config.ensure_dirs()
    _adopt_legacy_db()
    with db() as conn:
        conn.executescript(SCHEMA)
        # 轻量迁移：老库补充系列自定义名称 / 备注 / 真实目录 / 隐藏标记列
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(series)")}
        for name, ddl in (
            ("custom_name", "TEXT"),
            ("remark", "TEXT"),
            # 真实目录：写真系列按工作室归组时 dir_path 存的是虚拟键，info.json 需写到真实目录
            ("dir_hint", "TEXT"),
            # 从书库「移除」但保留磁盘资源（右移写真卡片的「移除写真」）
            ("hidden", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in cols:
                conn.execute(f"ALTER TABLE series ADD COLUMN {name} {ddl}")
        _migrate_schema(conn)


def library_provider(conn: sqlite3.Connection):
    """库路径也需要进入 PathProvider 白名单。"""
    roots = set(config.ROOTS)
    for row in conn.execute("SELECT path FROM libraries"):
        roots.add(row["path"])
    return sorted(roots)


def touch_progress(conn: sqlite3.Connection, book_id: int, page: int, total: int) -> None:
    now = time.time()
    finished = 1 if total and page >= total else 0
    conn.execute(
        """
        INSERT INTO progress(book_id, page_no, page_count, finished, started, updated)
        VALUES(?, ?, ?, ?, ?, ?)
        ON CONFLICT(book_id) DO UPDATE SET
            page_no=excluded.page_no,
            page_count=excluded.page_count,
            finished=excluded.finished,
            updated=excluded.updated
        """,
        (book_id, page, total, finished, now, now),
    )


def load_json(value: str) -> dict:
    try:
        data = json.loads(value or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}
