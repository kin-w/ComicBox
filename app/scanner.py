"""文件系统扫描与目录索引。

目录 → 系列 → 单行本的推导规则（四项目取并集）：
1. Komga：包含漫画文件的目录即系列，隐藏目录跳过，封面侧车文件参与识别。
2. Kavita：卷 / 话文件夹向上回退（Series/Vol.01/ch01.cbz → Series），
   平铺目录按文件名解析系列名，Specials 目录单独处理。
3. Mango：目录可递归嵌套成子系列，条目按自然排序。
4. Suwayomi：章节/卷数字识别、图片目录即一章。

扫描为增量式：按 file_path 唯一键 upsert，未出现的书与空系列自动清理。
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Optional

from . import config, db, formats, naming

LIBRARY_TYPES = {"comic", "western", "book", "image", "photo"}

# 常见的“内容包装目录”：其上级目录才是真正的系列/作品目录
WRAPPER_DIRS = {
    "gallery", "galleries", "content", "contents", "images", "image",
    "pages", "page", "pic", "pics", "图片", "内容", "相册",
}


def _is_wrapper_dir(name: str) -> bool:
    return (name or "").strip().lower() in WRAPPER_DIRS


def _folder_assets(dirpath: str) -> tuple[int, int]:
    """统计图片目录的总大小与视频数量（写真套图里常混有短片）。

    扫描时一次性量好并存进索引，页面渲染就不用再逐目录读盘，
    不会因为 NAS 上的目录条目多而拖慢写真列表。
    """
    total = 0
    videos = 0
    try:
        with os.scandir(dirpath) as it:
            for entry in it:
                if naming.should_skip(entry.name):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    total += entry.stat().st_size
                except OSError:
                    continue
                if naming.is_video(entry.name):
                    videos += 1
    except OSError:
        return 0, 0
    return total, videos


@dataclass
class ScannedBook:
    path: str
    name: str
    format: str
    size: int
    page_count: int
    parsed: naming.ParsedName
    metadata: dict = field(default_factory=dict)
    modified: float = 0.0
    error: str = ""


@dataclass
class ScannedSeries:
    key: str
    dir_path: str
    name: str
    books: list[ScannedBook] = field(default_factory=list)
    cover_file: str = ""
    metadata: dict = field(default_factory=dict)
    oneshot: bool = False


@dataclass
class ScanState:
    id: str
    library_id: int
    library_name: str
    status: str = "queued"
    total: int = 0
    done: int = 0
    series: int = 0
    books: int = 0
    current: str = ""
    errors: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    finished: Optional[float] = None

    def public(self) -> dict:
        return {
            "id": self.id,
            "libraryId": self.library_id,
            "libraryName": self.library_name,
            "status": self.status,
            "total": self.total,
            "done": self.done,
            "series": self.series,
            "books": self.books,
            "current": self.current,
            "errors": self.errors[-20:],
            "started": self.started,
            "finished": self.finished,
        }


class ScanManager:
    def __init__(self) -> None:
        self.states: dict[str, ScanState] = {}
        self._locks: dict[int, threading.Lock] = {}
        self._guard = threading.Lock()
        self._last: dict[int, ScanState] = {}
        self._pending: set[int] = set()

    # -------------------------------------------------- 对外 ----------
    def start(self, library_id: int) -> ScanState:
        with db.db() as conn:
            row = conn.execute("SELECT * FROM libraries WHERE id=?", (library_id,)).fetchone()
        if row is None:
            raise ValueError("书库不存在")
        lock = self._locks.setdefault(library_id, threading.Lock())
        if not lock.acquire(blocking=False):
            state = self._last.get(library_id)
            if state:
                return state
            raise ValueError("该库正在扫描中")
        state = ScanState(uuid.uuid4().hex[:12], library_id, row["name"])
        self.states[state.id] = state
        self._last[library_id] = state
        threading.Thread(target=self._run, args=(state, dict(row), lock), daemon=True).start()
        return state

    def restart(self, library_id: int) -> ScanState:
        """配置变更后重扫；若正在扫描，排队等当前这轮结束后自动再跑一次。"""
        lock = self._locks.setdefault(library_id, threading.Lock())
        if not lock.acquire(blocking=False):
            with self._guard:
                self._pending.add(library_id)
            state = self._last.get(library_id)
            if state:
                return state
            raise ValueError("该库正在扫描中")
        lock.release()
        return self.start(library_id)

    def last(self, library_id: int) -> Optional[dict]:
        state = self._last.get(library_id)
        return state.public() if state else None

    # -------------------------------------------------- 内部 ----------
    def _run(self, state: ScanState, library: dict, lock: threading.Lock) -> None:
        try:
            state.status = "scanning"
            self._scan(state, library)
            state.status = "done"
        except Exception as exc:  # noqa: BLE001
            state.status = "error"
            state.errors.append(f"{exc}")
            traceback.print_exc()
        finally:
            state.finished = time.time()
            lock.release()
            with self._guard:
                pending = library["id"] in self._pending
                self._pending.discard(library["id"])
            if pending:
                try:
                    self.start(library["id"])
                except ValueError:
                    pass

    def _scan(self, state: ScanState, library: dict) -> None:
        root = os.path.realpath(library["path"])
        lib_type = library["type"] if library["type"] in LIBRARY_TYPES else "comic"
        options = db.load_json(library.get("options", "{}"))
        exclusions = set(options.get("excludeDirs") or []) | set(config.load_settings().get("excludeDirs", []))
        oneshot_dir = (options.get("oneshotDir") or "").strip().lower()
        scan_archives = options.get("scanArchives", True)
        scan_pdf = options.get("scanPdf", True)
        scan_epub = options.get("scanEpub", True)
        scan_images = options.get("scanImages", True)
        comic_mode = lib_type in ("western",)
        photo_mode = lib_type == "photo"

        if not (os.path.isdir(root) and os.access(root, os.R_OK)):
            raise ValueError(f"目录不可访问: {root}")

        state.current = "遍历目录"
        series_map: dict[str, ScannedSeries] = {}
        dir_covers: dict[str, str] = {}
        errors: list[str] = []

        for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
            dirnames[:] = sorted(
                [d for d in dirnames if not naming.should_skip(d) and d.lower() not in {x.lower() for x in exclusions}],
                key=naming.natural_key,
            )
            files = [f for f in filenames if not naming.should_skip(f)]
            state.total += 1
            state.current = os.path.relpath(dirpath, root) or "."
            if state.total % 40 == 0:
                time.sleep(0)  # 让出调度

            book_files = []
            image_files = []
            cover_file = ""
            for name in files:
                if naming.is_cover_name(name) and naming.is_image(name):
                    cover_file = os.path.join(dirpath, name)
                    continue
                if naming.is_image(name):
                    image_files.append(name)
                    continue
                ext = naming.ext_of(name)
                if naming.is_archive(name) and scan_archives:
                    book_files.append(name)
                elif ext == ".pdf" and scan_pdf:
                    book_files.append(name)
                elif ext == ".epub" and scan_epub:
                    book_files.append(name)

            if not book_files and not image_files:
                # 只有封面的目录：记录封面，供其子目录（章节）归属的系列使用
                if cover_file:
                    dir_covers[os.path.realpath(dirpath)] = cover_file
                continue

            # 纯图片目录视为一章（Suwayomi 本地源 / Kavita Image 库）
            photo = None
            if not book_files and image_files and scan_images:
                book_files = []
                folder_name = os.path.basename(dirpath)
                display_name = folder_name
                if _is_wrapper_dir(folder_name):
                    # gallery/images 等只是内容目录，用其上级目录作为作品名
                    display_name = os.path.basename(os.path.dirname(dirpath)) or folder_name
                parsed = naming.parse_filename(display_name, comic_mode, photo_mode)
                photo = parsed.photo
                folder_size, video_count = _folder_assets(dirpath)
                metadata = {}
                if video_count:
                    metadata["videos"] = video_count
                book_name = naming.clean_title(display_name)
                if photo is not None:
                    # 写真套图：书名用编号，系列按出镜人物归组
                    book_name = photo.title or book_name
                    metadata.update(
                        {
                            "genre": "写真",
                            "title": photo.name,
                            "publisher": photo.studio,
                            "date": photo.date,
                            "models": photo.models,
                            "year": photo.date[:4] if photo.date else "",
                        }
                    )
                folder_book = ScannedBook(
                    path=dirpath,
                    name=book_name,
                    format="folder",
                    size=folder_size,
                    page_count=len(image_files),
                    parsed=parsed,
                    metadata=metadata,
                )
                book_files = [folder_book]
            elif book_files:
                book_files = [n for n in book_files]

            # 系列归属
            series_key, series_dir = self._resolve_series(
                dirpath, root, lib_type, bool(cover_file), oneshot_dir, dir_covers
            )

            # 向上查找最近一级封面目录（支持系列根目录放 cover.jpg、章节子目录放图片）
            resolved_cover = cover_file or self._find_cover(dirpath, root, dir_covers)

            def series_for(book):
                if photo is not None and photo.series:
                    # 写真：按站点归组为一个系列，出镜人物保留在 metadata.models 中作为标签/筛选维度。
                    # 系列名优先取站点目录名（写真目录的上一级，如「秀人网」），
                    # 否则取方括号站点名，最后回退到出镜人物名。
                    parent = os.path.dirname(dirpath.rstrip("/\\")) if dirpath else ""
                    parent_name = os.path.basename(parent) if parent and os.path.realpath(parent) != os.path.realpath(root) else ""
                    series_name = parent_name or (photo.studio or "").strip() or photo.series
                    key = f"{root}::photo::{naming.normalize_for_match(series_name)}"
                    path = parent if parent_name else (series_dir or dirpath)
                    item = series_map.get(key)
                    if item is None:
                        item = ScannedSeries(
                            key=key,
                            dir_path=path,
                            name=series_name,
                            cover_file=resolved_cover,
                        )
                        series_map[key] = item
                    elif resolved_cover and not item.cover_file:
                        item.cover_file = resolved_cover
                    return item
                if series_dir is not None:
                    key, path, flat = series_key, series_dir, ""
                else:
                    # 平铺根目录：每个文件按文件名解析出的系列名独立分组
                    flat = naming.clean_title(book.parsed.series or book.name) or naming.clean_title(
                        os.path.basename(root)
                    )
                    key = f"{root}::{naming.normalize_for_match(flat)}"
                    path = key
                item = series_map.get(key)
                if item is None:
                    item = ScannedSeries(
                        key=key,
                        dir_path=path,
                        name=flat or naming.clean_title(os.path.basename(path)),
                        cover_file=resolved_cover,
                        oneshot=bool(flat),
                    )
                    series_map[key] = item
                elif resolved_cover and not item.cover_file:
                    item.cover_file = resolved_cover
                return item

            for raw in book_files:
                if isinstance(raw, ScannedBook):
                    book = raw
                else:
                    book = self._inspect_book(os.path.join(dirpath, raw), comic_mode, errors)
                if book is None:
                    continue
                series_for(book).books.append(book)
                state.done += 1
                if state.done % 25 == 0:
                    state.current = book.path

        state.current = "写入索引"
        self._persist(state, library, list(series_map.values()), errors)
        state.errors.extend(errors[:50])

    def _find_cover(self, dirpath: str, root: str, dir_covers: dict[str, str]) -> str:
        """自当前目录向上查找最近一级封面（不含库根目录），用于章节子目录继承系列封面。"""
        cur = dirpath
        while True:
            hit = dir_covers.get(os.path.realpath(cur))
            if hit:
                return hit
            if os.path.realpath(cur) == os.path.realpath(root):
                return ""
            parent = os.path.dirname(cur)
            if parent == cur:
                return ""
            cur = parent

    def _resolve_series(
        self,
        dirpath: str,
        root: str,
        lib_type: str,
        has_cover: bool,
        oneshot_dir: str,
        cover_dirs: Optional[dict[str, str]] = None,
    ) -> tuple[str, Optional[str]]:
        if os.path.realpath(dirpath) == root:
            return "", None
        if oneshot_dir and oneshot_dir in dirpath.lower().replace("\\", "/"):
            return f"oneshot::{dirpath}", dirpath
        cur = dirpath
        while True:
            parent = os.path.dirname(cur)
            if os.path.realpath(parent) == root or parent == cur:
                break
            if naming.is_volume_folder(os.path.basename(cur)):
                # 章节/卷目录（含自带封面的章节）统一归到上级系列
                cur = parent
                continue
            if has_cover and cur == dirpath:
                break  # 普通目录自带封面视为系列根
            break
        # 下载器结构：作品目录放 cover.jpg，子目录是章节（名称可能不含“第X话”）
        # 当前目录自身无封面时，归入最近一级带封面的祖先目录
        if not has_cover and cover_dirs:
            probe = dirpath
            while True:
                parent = os.path.dirname(probe)
                if parent == probe or os.path.realpath(parent) == os.path.realpath(root):
                    break
                if os.path.realpath(parent) in cover_dirs:
                    cur = parent
                    break
                probe = parent
        # gallery/images 等内容包装目录向上回退，避免把 “gallery” 当成作品名
        while os.path.realpath(cur) != os.path.realpath(root):
            parent = os.path.dirname(cur)
            if parent == cur or os.path.realpath(parent) == root:
                break
            if _is_wrapper_dir(os.path.basename(cur)):
                cur = parent
                continue
            break
        if os.path.realpath(cur) == root:
            return "", None
        return os.path.realpath(cur), os.path.realpath(cur)

    def _inspect_book(self, path: str, comic_mode: bool, errors: list[str]) -> Optional[ScannedBook]:
        stem = os.path.splitext(os.path.basename(path))[0]
        parsed = naming.parse_filename(stem, comic_mode)
        fmt = formats.detect_format(path)
        pages = 0
        metadata: dict = {}
        error = ""
        try:
            source = formats.open_book(path)
            try:
                pages = len(source.pages())
            finally:
                source.close()
            ci = formats.read_comicinfo(path)
            if ci is not None:
                metadata = {
                    "series": ci.series,
                    "title": ci.title,
                    "summary": ci.summary,
                    "writer": ci.writer,
                    "penciller": ci.penciller,
                    "genre": ci.genre,
                    "year": ci.year,
                    "publisher": ci.publisher,
                    "language": ci.language,
                }
                if ci.volume:
                    parsed.volume = ci.volume
                    parsed.volume_sort = naming.numeric_value(ci.volume, naming.LOOSE_LEAF)
                if ci.number:
                    parsed.chapter = ci.number
                    parsed.chapter_sort = naming.numeric_value(ci.number, naming.LOOSE_LEAF)
        except Exception as exc:  # noqa: BLE001
            error = f"{os.path.basename(path)}: {exc}"
            errors.append(error)
        try:
            st = os.stat(path)
            size, modified = st.st_size, st.st_mtime
        except OSError:
            size, modified = 0, 0
        return ScannedBook(
            path=os.path.realpath(path),
            name=parsed.title or stem,
            format=fmt,
            size=size,
            page_count=pages,
            parsed=parsed,
            metadata=metadata,
            modified=modified,
            error=error,
        )

    # -------------------------------------------------- 入库 ----------
    def _persist(
        self, state: ScanState, library: dict, series_list: list[ScannedSeries], errors: list[str]
    ) -> None:
        now = time.time()
        lib_id = library["id"]
        # 遍历期间书库类型可能被改过，此时按旧类型算出的系列/章节结构必须丢弃，
        # 否则会把漫画结构写回已经改成写真的库。
        with db.db() as chk:
            row = chk.execute("SELECT type FROM libraries WHERE id=?", (lib_id,)).fetchone()
        if row is None or row["type"] != library["type"]:
            state.current = "书库类型已变更，跳过本次索引"
            return
        conn = db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            seen_series: list[str] = []
            seen_books: list[str] = []

            for series in series_list:
                books = [b for b in series.books if b.page_count > 0 or not b.error]
                if not books:
                    continue
                books.sort(
                    key=lambda b: (0 if b.parsed.volume else 1, b.parsed.volume_sort, b.parsed.chapter_sort, naming.natural_key(b.name))
                )
                display = series.name
                meta_series = {b.metadata.get("series") for b in books if b.metadata.get("series")}
                if len(meta_series) == 1 and series.oneshot is False and not display:
                    display = next(iter(meta_series))
                if not display:
                    display = naming.clean_title(os.path.basename(series.dir_path)) or "未命名系列"
                summary = next((b.metadata.get("summary") for b in books if b.metadata.get("summary")), "")
                writer = next((b.metadata.get("writer") for b in books if b.metadata.get("writer")), "")
                genre = next((b.metadata.get("genre") for b in books if b.metadata.get("genre")), "")
                year = next((b.metadata.get("year") for b in books if b.metadata.get("year")), "")
                total_pages = sum(b.page_count for b in books)

                row = conn.execute(
                    "SELECT id FROM series WHERE dir_path=?", (series.key,)
                ).fetchone()
                if row is None:
                    cur = conn.execute(
                        """INSERT INTO series(library_id,name,sort_name,dir_path,dir_hint,cover_file,
                               book_count,page_count,summary,writer,genre,year,oneshot,created,updated)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            lib_id, display, display.lower(), series.key, series.dir_path, series.cover_file,
                            len(books), total_pages, summary, writer, genre, year,
                            1 if series.oneshot else 0, now, now,
                        ),
                    )
                    series_id = cur.lastrowid
                else:
                    series_id = row["id"]
                    conn.execute(
                        """UPDATE series SET library_id=?,name=?,sort_name=?,dir_hint=?,cover_file=?,
                               book_count=?,page_count=?,summary=?,writer=?,genre=?,year=?,oneshot=?,
                               updated=? WHERE id=?""",
                        (
                            lib_id, display, display.lower(), series.dir_path, series.cover_file,
                            len(books), total_pages, summary, writer, genre, year,
                            1 if series.oneshot else 0, now, series_id,
                        ),
                    )
                seen_series.append(series.key)

                for book in books:
                    meta = dict(book.metadata)
                    meta["error"] = book.error
                    row = conn.execute(
                        "SELECT id FROM books WHERE file_path=?", (book.path,)
                    ).fetchone()
                    if row is None:
                        conn.execute(
                            """INSERT INTO books(series_id,name,sort_name,file_path,format,size,page_count,
                                   volume,chapter,volume_sort,chapter_sort,is_special,metadata,modified,created)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                series_id, book.name, book.name.lower(), book.path, book.format,
                                book.size, book.page_count, book.parsed.volume, book.parsed.chapter,
                                book.parsed.volume_sort, book.parsed.chapter_sort,
                                1 if book.parsed.is_special else 0,
                                json.dumps(meta, ensure_ascii=False), book.modified, now,                            ),
                        )
                    else:
                        conn.execute(
                            """UPDATE books SET series_id=?,name=?,sort_name=?,format=?,size=?,page_count=?,
                                   volume=?,chapter=?,volume_sort=?,chapter_sort=?,is_special=?,metadata=?,
                                   modified=? WHERE id=?""",
                            (
                                series_id, book.name, book.name.lower(), book.format, book.size,
                                book.page_count, book.parsed.volume, book.parsed.chapter,
                                book.parsed.volume_sort, book.parsed.chapter_sort,
                                1 if book.parsed.is_special else 0,
                                json.dumps(meta, ensure_ascii=False), book.modified, row["id"],
                            ),
                        )
                    seen_books.append(book.path)
                state.series += 1

            # 清理已删除的书本与系列
            if seen_books:
                placeholders = ",".join("?" * len(seen_books))
                conn.execute(
                    f"""DELETE FROM books WHERE series_id IN
                        (SELECT id FROM series WHERE library_id=?)
                        AND file_path NOT IN ({placeholders})""",
                    (lib_id, *seen_books),
                )
            else:
                conn.execute(
                    "DELETE FROM books WHERE series_id IN (SELECT id FROM series WHERE library_id=?)",
                    (lib_id,),
                )
            if seen_series:
                placeholders = ",".join("?" * len(seen_series))
                conn.execute(
                    f"DELETE FROM series WHERE library_id=? AND dir_path NOT IN ({placeholders})",
                    (lib_id, *seen_series),
                )
            else:
                conn.execute("DELETE FROM series WHERE library_id=?", (lib_id,))
            conn.execute(
                "DELETE FROM series WHERE library_id=? AND id NOT IN (SELECT DISTINCT series_id FROM books)",
                (lib_id,),
            )
            conn.execute("UPDATE libraries SET last_scan=? WHERE id=?", (now, lib_id))
            conn.execute("COMMIT")
            state.books = len(seen_books)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


manager = ScanManager()


