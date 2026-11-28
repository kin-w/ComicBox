"""网络源漫画下载任务。

把网络源的章节图片逐页落盘为本地书库的目录结构：
    {书库}/{作品名}/cover.jpg
    {书库}/{作品名}/{章节名}/0001.jpg

下载在后台线程执行，进度保存在内存字典中供前端轮询；
任务结束后触发对应书库扫描，即可在书库中看到作品。
"""
from __future__ import annotations

import errno
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from typing import Optional

from . import config, network, scanner, services
from .sources import PathAccessError

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_JOB_TTL = 3600  # 完成的任务保留 1 小时供前端读取

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _safe_name(value: str, fallback: str = "") -> str:
    text = _BAD_CHARS.sub(" ", str(value or "")).strip().strip(".")
    text = re.sub(r"\s{2,}", " ", text)
    return text[:120] or fallback


def _ext_of(data: bytes) -> str:
    if not data:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:2] == b"BM":
        return ".bmp"
    return ".jpg"


def _chapter_folder(chapter: dict, index: int, pad: int = 0, total: int = 0) -> str:
    name = _safe_name(chapter.get("name") or "", "")
    if pad < 0:
        return name or ("第 %d 话" % (index + 1))
    # 编号由文件名前缀提供，去掉章节名里重复的「第X话 / 12.」前缀
    stripped = re.sub(r"^第\s*\d+(?:\.\d+)?\s*[话話集章回节節]\s*[：:\-—、. ]*", "", name)
    stripped = re.sub(r"^\d+(?:\.\d+)?\s*[-—、.：: ]+\s*(?=\S)", "", stripped)
    stripped = stripped.strip(" ·-—、.：:\t")
    base = stripped.strip() or name or ("第 %d 话" % (index + 1))
    width = pad or (len(str(total)) if total > 1 else 2)
    return _safe_name(f"{index + 1:0{width}d} {base}", base)


def _numbered_name(index: int, pad: int, total: int, ext: str) -> str:
    width = pad or (len(str(total)) if total > 1 else 2)
    return f"{index:0{width}d}{ext}"


def _resolve_root(root_path: str) -> str:
    """校验直接下载目录必须位于允许的漫画根目录内。"""
    raw = str(root_path or "").strip()
    if not raw:
        raise ValueError("下载目录不能为空")
    try:
        real = services.provider().resolve(raw)
    except PathAccessError as exc:
        raise ValueError("下载目录必须位于漫画根目录内") from exc
    if not os.path.isdir(real):
        raise ValueError("下载目录不存在")
    return real


def _prepare_root(path: str) -> None:
    """提前建目录并试写，把只读挂载 / 权限问题转成可读的提示。"""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".comicbox_write_test")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.remove(probe)
    except OSError as exc:
        if exc.errno == errno.EROFS:
            raise ValueError(
                "下载目录是只读挂载，无法写入。请修改 docker-compose.yml，"
                "去掉漫画目录的 read_only: true 后重新部署（docker compose up -d）"
            ) from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise ValueError("下载目录没有写入权限：" + path) from exc
        raise ValueError(f"无法创建下载目录：{path}（{exc}）") from exc


def _cover_bytes(src: network.NetworkSource, comic_id: str, cover_url: str) -> Optional[bytes]:
    if not cover_url:
        return None
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(cover_url).query)
        if hasattr(src, "cover_png"):
            return src.cover_png((query.get("id") or [comic_id])[0])
        url = (query.get("u") or [""])[0]
        if not url:
            return None
        return src.cover_bytes(url)
    except Exception:  # noqa: BLE001 封面失败不影响章节下载
        return None


_DOWNLOADED_PATH = os.path.join(config.DATA_DIR, "downloaded.json")
_downloaded_lock = threading.Lock()


def _download_key(source: str, comic_id: str) -> str:
    return "%s|%s" % (source, comic_id)


def _load_downloaded() -> dict:
    try:
        with open(_DOWNLOADED_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# 下载状态索引：写进「下载目标目录」（漫画根目录或书库目录）而不是 data 卷，
# 这样重新部署、清空配置后，磁盘上的作品依然能被认成「已下载」。
_INDEX_NAME = ".comicbox-downloads.json"
_index_cache: dict[str, tuple[float, dict]] = {}
_index_lock = threading.Lock()
_index_write_lock = threading.Lock()
_backfilled = False


def _index_path(base: str) -> str:
    return os.path.join(base, _INDEX_NAME)


def _read_index(base: str) -> dict:
    path = _index_path(base)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _index_lock:
        cached = _index_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    works = data.get("works") if isinstance(data, dict) else None
    works = works if isinstance(works, dict) else {}
    with _index_lock:
        _index_cache[path] = (mtime, works)
    return works


def _write_index(base: str, key: str, root: str, title: str, chapters: dict) -> None:
    with _index_write_lock:
        _write_index_locked(base, key, root, title, chapters)


def _write_index_locked(base: str, key: str, root: str, title: str, chapters: dict) -> None:
    path = _index_path(base)
    data = {"format": "comicbox/downloads/1", "works": dict(_read_index(base))}
    rec = data["works"].get(key)
    rec = rec if isinstance(rec, dict) else {}
    merged = rec.get("chapters")
    merged = dict(merged) if isinstance(merged, dict) else {}
    merged.update(chapters)
    data["works"][key] = {
        "title": title or rec.get("title") or "",
        "dir": os.path.relpath(root, base) if root else (rec.get("dir") or ""),
        "updated": time.time(),
        "chapters": merged,
    }
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        return
    with _index_lock:
        _index_cache.pop(path, None)


def _bases() -> list[str]:
    """可能存放下载内容的目录：配置的漫画根目录 + 漫画 / 美漫类型书库目录。"""
    bases: list[str] = []
    for path in getattr(config, "ROOTS", []) or []:
        if path and os.path.isdir(path) and path not in bases:
            bases.append(path)
    try:
        for lib in services.list_libraries():
            path = lib.get("path") or ""
            if lib.get("type") in ("comic", "western") and path and os.path.isdir(path) and path not in bases:
                bases.append(path)
    except Exception:  # noqa: BLE001 书库查询失败时只用根目录
        pass
    return bases


def _mark_downloaded(
    source: str,
    comic_id: str,
    chapter_id: str,
    name: str,
    path: str,
    base: str = "",
    root: str = "",
    title: str = "",
) -> None:
    if not comic_id:
        return
    key = _download_key(source, comic_id)
    with _downloaded_lock:
        data = _load_downloaded()
        rec = data.get(key) or {}
        chapters = rec.get("chapters")
        if not isinstance(chapters, dict):
            chapters = {}
        chapters[str(chapter_id)] = {
            "name": name,
            "path": path,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        rec["chapters"] = chapters
        rec["updated"] = time.time()
        data[key] = rec
        tmp = _DOWNLOADED_PATH + ".tmp"
        try:
            os.makedirs(os.path.dirname(_DOWNLOADED_PATH), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, _DOWNLOADED_PATH)
        except OSError:
            pass
    if base and root:
        _write_index(
            base,
            key,
            root,
            title,
            {
                str(chapter_id): {
                    "name": name,
                    "folder": os.path.basename(path.rstrip(os.sep)),
                    "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            },
        )


def _backfill_indexes() -> None:
    """把旧的 data/downloaded.json 迁移到磁盘索引，老下载记录不必重下。"""
    global _backfilled
    if _backfilled:
        return
    _backfilled = True
    data = _load_downloaded()
    if not data:
        return
    bases = _bases()
    if not bases:
        return
    for key, rec in list(data.items()):
        chapters = rec.get("chapters") if isinstance(rec, dict) else None
        if not isinstance(chapters, dict) or not chapters:
            continue
        path = ""
        for meta in chapters.values():
            path = str((meta or {}).get("path") or "")
            if path:
                break
        if not path:
            continue
        root = os.path.dirname(path.rstrip(os.sep))
        base = ""
        for cand in bases:
            if root == cand or root.startswith(cand + os.sep):
                base = cand
                break
        if not base:
            continue
        payload = {}
        for cid, meta in chapters.items():
            meta = meta if isinstance(meta, dict) else {}
            payload[str(cid)] = {
                "name": meta.get("name") or "",
                "folder": os.path.basename(str(meta.get("path") or "").rstrip(os.sep)),
                "at": meta.get("at") or "",
            }
        _write_index(base, key, root, "", payload)


def downloaded_chapters(source: str, comic_id: str) -> list[str]:
    """已下载章节：data 记录 + 各下载目录里的磁盘索引取并集。"""
    key = _download_key(source, comic_id)
    _backfill_indexes()
    with _downloaded_lock:
        rec = _load_downloaded().get(key) or {}
    chapters = rec.get("chapters")
    ids = set(chapters.keys()) if isinstance(chapters, dict) else set()
    for base in _bases():
        rec = _read_index(base).get(key) or {}
        chs = rec.get("chapters")
        if isinstance(chs, dict):
            ids.update(str(cid) for cid in chs.keys())
    return sorted(ids)


def _write_info(
    root: str,
    source: str,
    comic_id: str,
    detail: Optional[network.NetComic],
    title: str = "",
    cover_name: str = "",
) -> None:
    """把作品信息写入封面同级的 info.json，便于离线保留来源元数据。"""
    data = {
        "format": "comicbox/1",
        "kind": "comic",
        "source": source,
        "comicId": comic_id,
        "title": (getattr(detail, "title", "") or title or ""),
        "author": getattr(detail, "author", "") or "",
        "description": getattr(detail, "description", "") or "",
        "genre": getattr(detail, "genre", "") or "",
        "tags": [t.strip() for t in str(getattr(detail, "genre", "") or "").replace("，", ",").split(",") if t.strip()],
        "status": getattr(detail, "status", "") or "",
        "region": getattr(detail, "region", "") or "",
        "category": getattr(detail, "category", "") or "",
        "type": getattr(detail, "type", "") or "",
        "updated": getattr(detail, "updated", "") or "",
        "published": getattr(detail, "published", "") or "",
        "cover": cover_name,
        "coverUrl": getattr(detail, "cover", "") or "",
        "people": [],
        "studio": getattr(detail, "author", "") or "",
        "date": "",
        "extra": {},
        "downloadedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    try:
        with open(os.path.join(root, "info.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass  # 信息文件失败不影响图片下载


def _prune() -> None:
    now = time.time()
    with _lock:
        for job_id, job in list(_jobs.items()):
            if job.get("state") in ("done", "error") and now - job.get("updated", now) > _JOB_TTL:
                _jobs.pop(job_id, None)


def get(job_id: str) -> Optional[dict]:
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def public(job: dict) -> dict:
    keys = (
        "id", "state", "title", "folder", "libraryId",
        "source", "sourceName", "comicId",
        "chaptersTotal", "chaptersDone", "pagesTotal", "pagesDone",
        "chapterPagesTotal", "chapterPagesDone", "added",
        "current", "error", "started", "updated",
    )
    return {key: job.get(key) for key in keys}


def list_jobs() -> list[dict]:
    """所有下载任务（进行中 + 最近完成），供「下载」页与导航角标读取。"""
    _prune()
    with _lock:
        jobs = [dict(job) for job in _jobs.values()]
    jobs.sort(key=lambda job: float(job.get("started") or 0), reverse=True)
    return [public(job) for job in jobs]


def start(
    source: str,
    comic_id: str,
    title: str,
    chapters: list[dict],
    library_id: int = 0,
    folder: str = "",
    root_path: str = "",
    chapter_pad: int = 0,
    page_pad: int = 0,
) -> dict:
    src = network.get_source(source)
    items = []
    for ch in (chapters or []):
        if not ch.get("id"):
            continue
        item = dict(ch)
        # 每章记住本次的编号设置：后续并入运行中任务时仍按各自选择命名
        item["chapterPad"] = chapter_pad
        item["pagePad"] = page_pad
        items.append(item)
    if not items:
        raise ValueError("没有可下载的章节")
    root_name = _safe_name(folder or title, "网络漫画")
    library: Optional[dict] = None
    if library_id:
        library = services.get_library(library_id)
        if not library:
            raise ValueError("书库不存在")
        if library.get("type") not in {"comic", "western"}:
            raise ValueError("只能下载到漫画 / 美漫类型的书库")
        if not os.path.isdir(library["path"]):
            raise ValueError("书库目录不存在")
        base = library["path"]
        root = os.path.join(base, root_name)
        mode = "library"
    else:
        base = _resolve_root(root_path)
        source_name = _safe_name(getattr(src, "name", "") or "网络源", "网络源")
        root = os.path.join(base, source_name, root_name)
        mode = "folder"

    _prepare_root(root)

    key = f"{source}|{comic_id}|{root}"
    _prune()
    with _lock:
        # 同一作品、同一保存目录的进行中任务：追加章节进入同一队列，共用一条进度
        for existing in _jobs.values():
            if existing.get("key") != key or existing.get("state") != "running":
                continue
            seen = existing.get("seen") or set()
            added = 0
            for ch in items:
                if ch["id"] in seen:
                    continue
                seen.add(ch["id"])
                existing.setdefault("items", []).append(ch)
                added += 1
            existing["seen"] = seen
            if added:
                existing["chaptersTotal"] = int(existing.get("chaptersTotal") or 0) + added
            existing["added"] = added
            existing["updated"] = time.time()
            return existing

    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    job = {
        "id": job_id,
        "key": key,
        "state": "running",
        "title": title or root_name,
        "folder": root_name,
        "source": source,
        "sourceName": getattr(src, "name", "") or source,
        "comicId": comic_id,
        "libraryId": library_id,
        "mode": mode,
        "base": base,
        "chaptersTotal": len(items),
        "chaptersDone": 0,
        "pagesTotal": 0,
        "pagesDone": 0,
        "chapterPagesTotal": 0,
        "chapterPagesDone": 0,
        "added": len(items),
        "items": list(items),
        "seen": {ch["id"] for ch in items},
        "current": "",
        "error": "",
        "root": root,
        "started": now,
        "updated": now,
    }
    with _lock:
        _jobs[job_id] = job
    threading.Thread(
        target=_run,
        args=(job_id, source, comic_id, items, library, root, base, chapter_pad, page_pad),
        daemon=True,
    ).start()
    return dict(job)


def _update(job_id: str, **patch) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return
        job.update(patch)
        job["updated"] = time.time()


def _run(
    job_id: str,
    source: str,
    comic_id: str,
    chapters: list[dict],
    library: Optional[dict],
    root: str,
    base: str = "",
    chapter_pad: int = 0,
    page_pad: int = 0,
) -> None:
    try:
        src = network.get_source(source)
        os.makedirs(root, exist_ok=True)

        detail: Optional[network.NetComic] = None
        if comic_id:
            try:
                detail = src.detail(comic_id)
            except Exception:  # noqa: BLE001 详情失败不影响下载
                detail = None
        with _lock:
            job = _jobs.get(job_id)
            job_title = str((job or {}).get("title") or "")

        cover = _cover_bytes(src, comic_id, getattr(detail, "cover", "") if detail else "")
        cover_name = ""
        if cover:
            cover_name = "cover" + _ext_of(cover)
            with open(os.path.join(root, cover_name), "wb") as fh:
                fh.write(cover)
        _write_info(root, source, comic_id, detail, job_title, cover_name)

        index = 0
        while True:
            with _lock:
                job = _jobs.get(job_id)
                if not job:
                    return
                items = list(job.get("items") or [])
                if index >= len(items):
                    job["state"] = "done"
                    job["current"] = ""
                    job["updated"] = time.time()
                    break
                chapter = items[index]
            name = chapter.get("name") or ("第 %d 话" % (index + 1))
            _update(job_id, current=name)
            ch_pad = int(chapter.get("chapterPad", chapter_pad))
            pg_pad = int(chapter.get("pagePad", page_pad))
            target = os.path.join(root, _chapter_folder(chapter, index, ch_pad, len(items)))
            os.makedirs(target, exist_ok=True)
            count = len(src.pages(comic_id, chapter["id"]))
            if not count:
                count = int(src.page_count(comic_id, chapter["id"], int(chapter.get("order") or 0)) or 0)
            with _lock:
                job = _jobs.get(job_id)
                if job:
                    job["pagesTotal"] = int(job.get("pagesTotal") or 0) + count
                    job["chapterPagesTotal"] = count
                    job["chapterPagesDone"] = 0
                    job["updated"] = time.time()
            saved = 0
            for page_index in range(count):
                data = b""
                for attempt in range(3):
                    try:
                        data = src.page(comic_id, chapter["id"], int(chapter.get("order") or 0), page_index)
                        break
                    except Exception:  # noqa: BLE001 站点偶发断连，重试两次
                        if attempt == 2:
                            raise
                        time.sleep(1.5 * (attempt + 1))
                if not data:
                    continue
                filename = _numbered_name(page_index + 1, pg_pad, count, _ext_of(data))
                with open(os.path.join(target, filename), "wb") as fh:
                    fh.write(data)
                saved += 1
                with _lock:
                    job = _jobs.get(job_id)
                    if job:
                        job["pagesDone"] = int(job.get("pagesDone") or 0) + 1
                        job["chapterPagesDone"] = int(job.get("chapterPagesDone") or 0) + 1
                        job["updated"] = time.time()
            if count and saved >= count:
                _mark_downloaded(
                    source, comic_id, chapter["id"], name, target,
                    base=base or root, root=root, title=job_title,
                )
            index += 1
            _update(job_id, chaptersDone=index)

        # 下载完扫描对应书库：书库模式直接扫该书库，目录模式扫路径等于下载目录的书库
        targets: list[int] = []
        if library:
            targets.append(int(library["id"]))
        elif base:
            try:
                for lib in services.list_libraries():
                    if lib.get("type") not in ("comic", "western"):
                        continue
                    if os.path.realpath(lib.get("path") or "") == os.path.realpath(base):
                        targets.append(int(lib["id"]))
            except Exception:  # noqa: BLE001 书库查询失败不影响文件已落盘
                pass
        for lib_id in targets:
            try:
                scanner.manager.start(lib_id)
            except Exception:  # noqa: BLE001 扫描失败不影响文件已落盘
                pass
    except Exception as exc:  # noqa: BLE001
        _update(job_id, state="error", error=str(exc) or "下载失败", updated=time.time())
