"""查询与媒体服务：书库/系列/单行本/封面/页面/进度。"""
from __future__ import annotations

import json
import os
import time
from typing import Optional

from . import config, db, formats, naming
from .sources import LocalPathProvider, registry

LIBRARY_TYPES = ("comic", "western", "book", "image", "photo")


# --------------------------------------------------------------- 路径 ------


def provider(scheme: str = "local"):
    """按当前书库集合动态构建白名单，避免重启才能识别新库。"""
    if scheme != "local":
        return registry.get(scheme)
    with db.db() as conn:
        roots = db.library_provider(conn)
    inst = LocalPathProvider(roots)
    registry._instances["local"] = inst
    return inst


def safe_path(path: str) -> str:
    """标准化路径访问接口：调用方只需给虚拟路径。"""
    return provider().resolve(path)


# --------------------------------------------------------------- 书库 ------


def list_libraries() -> list[dict]:
    with db.db() as conn:
        rows = conn.execute(
            """SELECT l.*, COUNT(s.id) AS series_count,
                      COALESCE(SUM(s.book_count),0) AS book_count
               FROM libraries l
               LEFT JOIN series s ON s.library_id = l.id AND COALESCE(s.hidden,0)=0
               GROUP BY l.id ORDER BY l.id"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_library(library_id: int) -> Optional[dict]:
    with db.db() as conn:
        row = conn.execute("SELECT * FROM libraries WHERE id=?", (library_id,)).fetchone()
    return dict(row) if row else None


def create_library(name: str, path: str, lib_type: str, options: dict) -> dict:
    real = safe_path(path)
    if not os.path.isdir(real):
        raise ValueError("目录不存在或不可访问")
    if lib_type not in LIBRARY_TYPES:
        raise ValueError("未知书库类型")
    now = time.time()
    import json as _json

    with db.tx() as conn:
        exists = conn.execute("SELECT id FROM libraries WHERE path=?", (real,)).fetchone()
        if exists:
            raise ValueError("该目录已存在书库")
        cur = conn.execute(
            "INSERT INTO libraries(name,path,type,options,created) VALUES(?,?,?,?,?)",
            (name.strip() or os.path.basename(real), real, lib_type, _json.dumps(options), now),
        )
        lib_id = cur.lastrowid
    return get_library(lib_id)


def update_library(library_id: int, patch: dict) -> dict:
    import json as _json

    current = get_library(library_id)
    if not current:
        raise ValueError("书库不存在")
    name = patch.get("name", current["name"])
    lib_type = patch.get("type", current["type"])
    if lib_type not in LIBRARY_TYPES:
        raise ValueError("未知书库类型")
    options = patch.get("options", db.load_json(current.get("options", "{}")))
    type_changed = lib_type != current["type"]
    with db.tx() as conn:
        conn.execute(
            "UPDATE libraries SET name=?, type=?, options=? WHERE id=?",
            (name, lib_type, _json.dumps(options, ensure_ascii=False), library_id),
        )
        # 类型变了，目录拆分方式完全不同：旧索引（系列/单行本/进度）已无意义，
        # 直接清空，交由后续扫描按新类型重建，避免写真库里还挂着漫画结构的条目。
        if type_changed:
            conn.execute("DELETE FROM series WHERE library_id=?", (library_id,))
            conn.execute("UPDATE libraries SET last_scan=NULL WHERE id=?", (library_id,))
    return get_library(library_id)


def delete_library(library_id: int) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM libraries WHERE id=?", (library_id,))


# --------------------------------------------------------------- 统计 ------

_SERIES_SQL = """
SELECT s.*, l.name AS library_name, l.type AS library_type,
       COALESCE(p.read_pages,0) AS read_pages,
       COALESCE(p.last_read,0) AS last_read,
       CASE WHEN s.page_count > 0 THEN COALESCE(p.read_pages,0) * 1.0 / s.page_count ELSE 0 END AS progress
FROM series s
JOIN libraries l ON l.id = s.library_id
LEFT JOIN (
    SELECT b.series_id,
           SUM(CASE WHEN pr.finished=1 THEN b.page_count ELSE pr.page_no END) AS read_pages,
           MAX(pr.updated) AS last_read
    FROM books b JOIN progress pr ON pr.book_id = b.id
    GROUP BY b.series_id
) p ON p.series_id = s.id
"""


def list_series(
    q: str = "",
    library_id: int = 0,
    sort: str = "name",
    status: str = "all",
    page: int = 1,
    size: int = 60,
    lib_type: str = "",
    exclude_lib_type: str = "",
) -> dict:
    where = ["COALESCE(s.hidden,0)=0"]
    params: list = []
    if library_id:
        where.append("s.library_id=?")
        params.append(library_id)
    if lib_type:
        where.append("l.type=?")
        params.append(lib_type)
    if exclude_lib_type:
        where.append("l.type<>?")
        params.append(exclude_lib_type)
    if q:
        where.append("(s.name LIKE ? OR s.custom_name LIKE ? OR s.writer LIKE ? OR s.genre LIKE ? OR s.remark LIKE ?)")
        like = f"%{q}%"
        params += [like, like, like, like, like]
    if status == "unread":
        where.append("COALESCE(p.read_pages,0) = 0")
    elif status == "reading":
        where.append("COALESCE(p.read_pages,0) > 0 AND COALESCE(p.read_pages,0) < s.page_count")
    elif status == "read":
        where.append("s.page_count > 0 AND COALESCE(p.read_pages,0) >= s.page_count")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    order = {
        "name": "s.sort_name ASC",
        "recent": "s.updated DESC",
        "added": "s.created DESC",
        "books": "s.book_count DESC",
        "reading": "last_read DESC",
    }.get(sort, "s.sort_name ASC")
    offset = max(0, (page - 1) * size)
    with db.db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM ({_SERIES_SQL} {clause})", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"{_SERIES_SQL} {clause} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, size, offset),
        ).fetchall()
    return {
        "items": [serialize_series(r) for r in rows],
        "total": total,
        "page": page,
        "size": size,
    }


def serialize_series(row) -> dict:
    data = dict(row)
    data["progress"] = round(min(1.0, max(0.0, data.get("progress") or 0)), 4)
    data["coverUrl"] = f"/api/series/{data['id']}/cover"
    # 自定义名称 / 备注只影响展示，不改动磁盘目录与文件
    data["file_name"] = data.get("name") or ""
    if (data.get("custom_name") or "").strip():
        data["name"] = data["custom_name"].strip()
    data["remark"] = (data.get("remark") or "").strip()
    return data


def update_series_meta(
    series_id: int,
    name: Optional[str] = None,
    remark: Optional[str] = None,
    writer: Optional[str] = None,
    summary: Optional[str] = None,
    genre: Optional[str] = None,
) -> Optional[dict]:
    """修改系列展示名称 / 备注及书本信息（不触碰源目录与文件）。name 传空字符串表示恢复原名。"""
    with db.db() as conn:
        row = conn.execute("SELECT id FROM series WHERE id=?", (series_id,)).fetchone()
        if row is None:
            return None
        if name is not None:
            conn.execute("UPDATE series SET custom_name=? WHERE id=?", ((name or "").strip() or None, series_id))
        if remark is not None:
            conn.execute("UPDATE series SET remark=? WHERE id=?", ((remark or "").strip() or None, series_id))
        if writer is not None:
            conn.execute("UPDATE series SET writer=? WHERE id=?", ((writer or "").strip() or None, series_id))
        if summary is not None:
            conn.execute("UPDATE series SET summary=? WHERE id=?", ((summary or "").strip() or None, series_id))
        if genre is not None:
            conn.execute("UPDATE series SET genre=? WHERE id=?", ((genre or "").strip() or None, series_id))
    return get_series(series_id, with_books=False)


def get_series(series_id: int, with_books: bool = True) -> Optional[dict]:
    with db.db() as conn:
        row = conn.execute(f"{_SERIES_SQL} WHERE s.id=?", (series_id,)).fetchone()
        if row is None:
            return None
        data = serialize_series(row)
        if with_books:
            books = conn.execute(
                """SELECT b.*, pr.page_no, pr.page_count AS read_count, pr.finished, pr.updated AS last_read
                   FROM books b LEFT JOIN progress pr ON pr.book_id=b.id
                   WHERE b.series_id=?
                   ORDER BY (b.volume IS NULL), b.volume_sort, b.chapter_sort, b.name""",
                (series_id,),
            ).fetchall()
            data["books"] = [serialize_book(b) for b in books]
            data["readBooks"] = sum(1 for b in data["books"] if b["finished"])
    return data


def serialize_book(row) -> dict:
    data = dict(row)
    data["metadata"] = db.load_json(data.get("metadata", "{}"))
    total = data.get("page_count") or 0
    page_no = data.get("page_no") or 0
    data["progress"] = 0.0 if not total else round(min(1.0, page_no / total), 4)
    data["started"] = bool(page_no)
    data["finished"] = bool(data.get("finished"))
    data["displayLabel"] = _book_label(data)
    data["pageUrl"] = f"/api/books/{data['id']}/pages"
    return data


def _book_label(book: dict) -> str:
    if book.get("is_special"):
        return "特别篇"
    meta = book.get("metadata") or {}
    if meta.get("genre") == "写真":
        return book.get("name") or "写真"
    vol, ch = book.get("volume"), book.get("chapter")
    parts = []
    if vol:
        parts.append(f"第 {vol} 卷")
    if ch:
        parts.append(f"第 {ch} 话")
    if not parts:
        parts.append(book.get("name") or "单话")
    return " ".join(parts)


def info_dir(series_id: int, data: Optional[dict] = None) -> str:
    """info.json 的读写目录。

    写真系列按工作室归组时，dir_path 存的是虚拟键（root::photo::工作室），
    真实目录另存于 dir_hint（扫描时写入）。未扫描到 dir_hint 的老索引按
    「所有条目共同的上一级目录」推断，最后才退到首个条目所在目录。
    """
    if data is None:
        with db.db() as conn:
            row = conn.execute("SELECT dir_hint, dir_path FROM series WHERE id=?", (series_id,)).fetchone()
        data = dict(row) if row else {}
    for candidate in (data.get("dir_hint"), data.get("dir_path")):
        if candidate and os.path.isdir(candidate):
            return candidate

    with db.db() as conn:
        rows = conn.execute(
            """SELECT b.file_path, l.type AS lib_type, l.path AS lib_path
               FROM books b JOIN series s ON s.id=b.series_id JOIN libraries l ON l.id=s.library_id
               WHERE b.series_id=? ORDER BY b.id""",
            (series_id,),
        ).fetchall()
    if not rows:
        return ""
    folders = []
    for row in rows:
        path = row["file_path"] or ""
        if not path:
            continue
        folders.append(path if os.path.isdir(path) else os.path.dirname(path))
    # 写真：条目都是 <工作室>/<套图>/，公共上一级就是工作室目录
    if folders and all(row["lib_type"] == "photo" for row in rows):
        parents = {os.path.dirname(folder) for folder in folders if folder}
        if len(parents) == 1:
            parent = parents.pop()
            root = rows[0]["lib_path"] or ""
            if (
                parent
                and os.path.isdir(parent)
                and (not root or os.path.realpath(parent) != os.path.realpath(root))
            ):
                return parent
    for folder in folders:
        if folder and os.path.isdir(folder):
            return folder
    return ""


def read_info(series_id: int, data: Optional[dict] = None) -> tuple[str, dict]:
    """返回 (目录, info.json 内容)，文件缺失或损坏时内容为空字典。"""
    folder = info_dir(series_id, data)
    if not folder:
        return "", {}
    try:
        with open(os.path.join(folder, "info.json"), "r", encoding="utf-8") as fh:
            info = json.load(fh)
    except (OSError, ValueError):
        return folder, {}
    return folder, (info if isinstance(info, dict) else {})


def series_models(series_id: int) -> list[str]:
    """写真系列下所有套图的出镜人物（去重保序），用于编辑信息时预填「人物」。"""
    with db.db() as conn:
        rows = conn.execute("SELECT metadata FROM books WHERE series_id=? ORDER BY id", (series_id,)).fetchall()
    out: list[str] = []
    for row in rows:
        for name in db.load_json(row["metadata"]).get("models") or []:
            if name and name not in out:
                out.append(name)
    return out


def touch_series(series_id: int) -> None:
    """标记系列信息已变更：封面缓存与前端封面 URL 都按 updated 失效。"""
    with db.tx() as conn:
        conn.execute("UPDATE series SET updated=? WHERE id=?", (time.time(), series_id))


def set_hidden(series_id: int, hidden: bool) -> None:
    """从书库隐藏系列（只隐藏索引记录，不动磁盘文件；重新扫描不会恢复）。"""
    with db.tx() as conn:
        conn.execute("UPDATE series SET hidden=? WHERE id=?", (1 if hidden else 0, series_id))


def list_hidden(lib_type: str = "") -> list[dict]:
    with db.db() as conn:
        rows = conn.execute(
            f"{_SERIES_SQL} WHERE COALESCE(s.hidden,0)=1" + (" AND l.type=?" if lib_type else "") + " ORDER BY s.name",
            (lib_type,) if lib_type else (),
        ).fetchall()
    return [serialize_series(r) for r in rows]


# --------------------------------------------------------------- 收藏 ------

FAVORITE_KINDS = ("network", "series")


def favorite_keys() -> list[str]:
    """已收藏项的统一键：`network:<源>|<漫画id>` / `series:<系列id>`。"""
    with db.db() as conn:
        rows = conn.execute("SELECT kind, ref FROM favorites").fetchall()
    return [f"{r['kind']}:{r['ref']}" for r in rows]


def favorite_count() -> int:
    """收藏总数（只有计数，不做全表取键，供点击收藏后的轻量响应使用）。"""
    with db.db() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM favorites").fetchone()
    return int(row["n"]) if row else 0


def favorite_summary() -> dict:
    keys = favorite_keys()
    return {"keys": keys, "count": len(keys)}


def list_favorites() -> list[dict]:
    with db.db() as conn:
        favs = [dict(r) for r in conn.execute("SELECT * FROM favorites ORDER BY created DESC").fetchall()]
        series_ids = [int(f["ref"]) for f in favs if f["kind"] == "series" and f["ref"].isdigit()]
        series_map: dict[int, dict] = {}
        if series_ids:
            placeholders = ",".join("?" * len(series_ids))
            rows = conn.execute(
                f"""SELECT s.id, s.name, s.book_count, s.page_count, s.updated,
                           COALESCE(pr.read_pages,0) AS read_pages, l.type AS library_type
                    FROM series s JOIN libraries l ON l.id=s.library_id
                    LEFT JOIN (
                        SELECT b.series_id,
                               SUM(CASE WHEN p.finished=1 THEN b.page_count ELSE p.page_no END) AS read_pages
                        FROM books b JOIN progress p ON p.book_id=b.id GROUP BY b.series_id
                    ) pr ON pr.series_id=s.id
                    WHERE s.id IN ({placeholders})""",
                series_ids,
            ).fetchall()
            series_map = {r["id"]: dict(r) for r in rows}
    items: list[dict] = []
    for fav in favs:
        payload = db.load_json(fav.get("payload", "{}"))
        if fav["kind"] == "network":
            items.append({
                "kind": "network",
                "ref": fav["ref"],
                "title": fav["title"] or payload.get("title", ""),
                "subtitle": fav["subtitle"],
                "cover": fav["cover"] or payload.get("cover", ""),
                "source": payload.get("source", ""),
                "comicId": payload.get("id", ""),
                "author": payload.get("author", ""),
                "genre": payload.get("genre", ""),
                "created": fav["created"],
            })
            continue
        series_id = int(fav["ref"]) if fav["ref"].isdigit() else 0
        row = series_map.get(series_id)
        if not row:
            continue  # 系列已被删除，不再展示
        total = row["page_count"] or 0
        items.append({
            "kind": "series",
            "ref": fav["ref"],
            "title": row["name"],
            "subtitle": "",
            "cover": "",
            "seriesId": series_id,
            "libraryType": row["library_type"],
            "bookCount": row["book_count"],
            "pageCount": row["page_count"],
            "updated": row["updated"],
            "progress": (row["read_pages"] / total) if total else 0,
            "created": fav["created"],
        })
    return items


def toggle_favorite(
    kind: str, ref: str, title: str = "", subtitle: str = "", cover: str = "", payload: Optional[dict] = None
) -> bool:
    """收藏/取消收藏，返回操作后的状态（True 为已收藏）。"""
    kind = (kind or "").strip()
    ref = (ref or "").strip()
    if kind not in FAVORITE_KINDS or not ref:
        raise ValueError("收藏参数无效")
    if kind == "series":
        if not ref.isdigit():
            raise ValueError("收藏参数无效")
        with db.db() as conn:
            if not conn.execute("SELECT 1 FROM series WHERE id=?", (int(ref),)).fetchone():
                raise ValueError("系列不存在")
    with db.tx() as conn:
        row = conn.execute("SELECT id FROM favorites WHERE kind=? AND ref=?", (kind, ref)).fetchone()
        if row:
            conn.execute("DELETE FROM favorites WHERE id=?", (row["id"],))
            return False
        conn.execute(
            "INSERT INTO favorites(kind,ref,title,subtitle,cover,payload,created) VALUES(?,?,?,?,?,?,?)",
            (kind, ref, title or "", subtitle or "", cover or "",
             json.dumps(payload or {}, ensure_ascii=False), time.time()),
        )
    return True


def get_book(book_id: int) -> Optional[dict]:
    with db.db() as conn:
        row = conn.execute(
            """SELECT b.*, s.name AS series_name, s.id AS series_id, pr.page_no, pr.finished
               FROM books b JOIN series s ON s.id=b.series_id
               LEFT JOIN progress pr ON pr.book_id=b.id WHERE b.id=?""",
            (book_id,),
        ).fetchone()
    return serialize_book(row) if row else None


# --------------------------------------------------------------- 首页 ------

def home_payload() -> dict:
    with db.db() as conn:
        counts = conn.execute(
            """SELECT (SELECT COUNT(*) FROM series WHERE COALESCE(hidden,0)=0) AS series,
                      (SELECT COUNT(*) FROM books) AS books,
                      (SELECT COUNT(*) FROM libraries) AS libraries,
                      (SELECT COUNT(*) FROM progress WHERE finished=1) AS finished"""
        ).fetchone()
        continue_rows = conn.execute(
            """SELECT b.id AS book_id, b.name AS book_name, b.page_count, pr.page_no,
                      s.id AS series_id, s.name AS series_name, pr.updated
               FROM progress pr
               JOIN books b ON b.id = pr.book_id
               JOIN series s ON s.id = b.series_id
               WHERE pr.finished = 0 AND pr.page_no > 0 AND COALESCE(s.hidden,0)=0
               ORDER BY pr.updated DESC LIMIT 8"""
        ).fetchall()
        recent_rows = conn.execute(
            f"{_SERIES_SQL} WHERE COALESCE(s.hidden,0)=0 ORDER BY s.created DESC LIMIT 12"
        ).fetchall()
        reading_rows = conn.execute(
            f"{_SERIES_SQL} WHERE COALESCE(p.read_pages,0) > 0 AND COALESCE(s.hidden,0)=0 ORDER BY last_read DESC LIMIT 8"
        ).fetchall()
    return {
        "stats": dict(counts),
        "continueReading": [
            {
                "bookId": r["book_id"],
                "seriesId": r["series_id"],
                "seriesName": r["series_name"],
                "bookName": r["book_name"],
                "page": r["page_no"],
                "pageCount": r["page_count"],
                "progress": round((r["page_no"] or 0) / (r["page_count"] or 1), 4),
                "updated": r["updated"],
            }
            for r in continue_rows
        ],
        "recentlyAdded": [serialize_series(r) for r in recent_rows],
        "reading": [serialize_series(r) for r in reading_rows],
    }


# ------------------------------------------------------------- 封面/页面 ---

_source_cache: dict[int, formats.BookSource] = {}
_source_lock = __import__("threading").Lock()


def _open_cached(book_id: int, path: str) -> formats.BookSource:
    with _source_lock:
        src = _source_cache.get(book_id)
        if src is None:
            src = formats.open_book(path)
            if len(_source_cache) > 24:
                _source_cache.clear()
            _source_cache[book_id] = src
        return src


def cover_path(series_id: int, width: int) -> str:
    return os.path.join(config.COVER_DIR, f"series-{series_id}-{width}.jpg")


def series_cover(series_id: int, width: int = 420) -> Optional[bytes]:
    width = max(120, min(1200, width))
    with db.db() as conn:
        series = conn.execute("SELECT * FROM series WHERE id=?", (series_id,)).fetchone()
        if series is None:
            return None
        first = conn.execute(
            "SELECT * FROM books WHERE series_id=? ORDER BY (volume IS NULL), volume_sort, chapter_sort, name LIMIT 1",
            (series_id,),
        ).fetchone()
    cache = cover_path(series_id, width)
    if os.path.isfile(cache) and os.path.getmtime(cache) >= (series["updated"] or 0) - 1:
        with open(cache, "rb") as fh:
            return fh.read()

    data = None
    # ① info.json 里指定的封面（相对系列目录，可用 ../ 指向子目录里的图）
    info_cover = _info_cover_path(series_id, dict(series))
    if info_cover:
        try:
            with open(info_cover, "rb") as fh:
                data = formats.make_cover(fh.read(), width)
        except OSError:
            data = None
    sidecar = series["cover_file"] or ""
    if data is None and sidecar and os.path.isfile(sidecar):
        # ② 侧车封面（Komga SidecarSeriesConsumer 规则）
        try:
            with open(sidecar, "rb") as fh:
                data = formats.make_cover(fh.read(), width)
        except OSError:
            data = None
    if data is None and first is not None:
        try:
            src = _open_cached(first["id"], first["file_path"])
            if src.pages():
                data = formats.make_cover(src.read(0), width)
        except Exception:
            data = None
    if data:
        try:
            with open(cache, "wb") as fh:
                fh.write(data)
        except OSError:
            pass
    return data


def _info_cover_path(series_id: int, series: dict) -> str:
    """info.json 的 cover 字段指向的文件；没有则返回空串。"""
    _, info = read_info(series_id, series)
    name = str(info.get("cover") or "").strip()
    if not name:
        return ""
    folder = info_dir(series_id, series)
    if not folder:
        return ""
    path = os.path.normpath(os.path.join(folder, name))
    return path if os.path.isfile(path) else ""


def book_thumb(book_id: int, width: int = 320) -> Optional[bytes]:
    book = get_book(book_id)
    if not book:
        return None
    cache = os.path.join(config.THUMB_DIR, f"book-{book_id}-{width}.jpg")
    if os.path.isfile(cache) and os.path.getmtime(cache) >= (book["modified"] or 0) - 1:
        with open(cache, "rb") as fh:
            return fh.read()
    try:
        # 优先使用目录内单独的封面文件（cover/封面/front 等），否则用第一页
        data = None
        fp = book.get("file_path") or ""
        if fp and os.path.isdir(fp):
            cover = _find_cover_file(fp)
            if cover:
                try:
                    with open(cover, "rb") as fh:
                        data = formats.thumbnail_bytes(fh.read(), width)
                except OSError:
                    data = None
        if data is None:
            src = _open_cached(book_id, fp)
            if src.pages():
                data = formats.thumbnail_bytes(src.read(0), width)
        if data is None:
            return None
        with open(cache, "wb") as fh:
            fh.write(data)
        return data
    except Exception:
        return None


def _find_cover_file(dirpath: str) -> str:
    """在写真/套图目录内查找封面文件，找不到返回空串。"""
    try:
        entries = sorted(os.scandir(dirpath), key=lambda e: e.name.lower())
    except OSError:
        return ""
    for e in entries:
        if not e.is_file():
            continue
        if naming.is_cover_name(e.name) and naming.is_image(e.name):
            return e.path
    return ""


def book_pages(book_id: int) -> Optional[dict]:
    book = get_book(book_id)
    if not book:
        return None
    src = _open_cached(book_id, book["file_path"])
    pages = src.pages()
    return {
        "bookId": book_id,
        "seriesId": book["series_id"],
        "seriesName": book["series_name"],
        "name": book["name"],
        "pageCount": len(pages),
        "format": book["format"],
        "pageNo": book.get("page_no") or 0,
        "finished": bool(book.get("finished")),
        "pageNames": [p.name for p in pages][:400],
    }


def page_bytes(book_id: int, index: int, width: int = 0) -> Optional[bytes]:
    book = get_book(book_id)
    if not book:
        return None
    src = _open_cached(book_id, book["file_path"])
    pages = src.pages()
    if index < 0 or index >= len(pages):
        return None
    data = src.read(index, width=width)
    if book["format"] != "pdf" and width:
        data = formats.to_jpeg(data, width=width, quality=86)
    return data


def save_progress(book_id: int, page: int) -> dict:
    book = get_book(book_id)
    if not book:
        raise ValueError("单行本不存在")
    total = book["page_count"] or 0
    page = max(0, min(int(page), total))
    with db.tx() as conn:
        db.touch_progress(conn, book_id, page, total)
    return {"bookId": book_id, "page": page, "pageCount": total}


def invalidate(series_id: int = 0, book_id: int = 0) -> None:
    with _source_lock:
        if book_id:
            _source_cache.pop(book_id, None)
        elif series_id:
            _source_cache.clear()
    for name in os.listdir(config.COVER_DIR) if os.path.isdir(config.COVER_DIR) else []:
        if not series_id or name.startswith(f"series-{series_id}-"):
            try:
                os.remove(os.path.join(config.COVER_DIR, name))
            except OSError:
                pass
