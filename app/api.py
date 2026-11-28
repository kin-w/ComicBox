"""REST API（/api/*）。"""
from __future__ import annotations

import json
import os
import shutil
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from . import auth, config, downloads, language, naming, network, proxy, scanner, services
from .sources import PathAccessError

router = APIRouter(prefix="/api")


class LoginBody(BaseModel):
    password: str = ""
    remember: bool = True


class LibraryBody(BaseModel):
    name: str = ""
    path: str
    type: str = "comic"
    options: dict = {}


class LibraryPatch(BaseModel):
    name: str | None = None
    type: str | None = None
    options: dict | None = None


class ProgressBody(BaseModel):
    page: int = 0


class SeriesPatch(BaseModel):
    name: str | None = None
    remark: str | None = None


class SettingsBody(BaseModel):
    theme: str | None = None
    locale: str | None = None
    accent: str | None = None
    pageFit: str | None = None
    readingMode: str | None = None
    direction: str | None = None
    doublePage: bool | None = None
    doubleTapZoom: bool | None = None
    chapterSort: str | None = None
    excludeDirs: list[str] | None = None
    scanOnStart: bool | None = None
    networkRules: list[dict] | None = None
    ruleSites: dict | None = None
    networkGroups: dict | None = None
    homeContinue: bool | None = None
    homeRecent: bool | None = None
    homeReading: bool | None = None
    ruleChapterFolders: str | None = None
    ruleVolumeFolders: str | None = None
    ruleCoverNames: str | None = None
    rulePhotoStudio: str | None = None
    rulePhotoDate: str | None = None
    rulePhotoNo: str | None = None
    rulePhotoSplit: str | None = None
    rulePhotoTags: str | None = None
    proxy: dict | None = None
    sourceProxy: dict | None = None
    siteAccounts: dict | None = None


# ------------------------------------------------------------- 会话 --------


@router.get("/session")
def session_info(request: Request):
    token = request.cookies.get(auth.COOKIE_NAME, "")
    return {
        "authEnabled": auth.enabled(),
        "authenticated": (not auth.enabled()) or auth.valid(token),
        "title": config.TITLE,
        "version": "1.0.0",
    }


@router.post("/login")
def login(body: LoginBody, request: Request, response: Response):
    if not auth.enabled():
        return {"ok": True}
    ip = request.client.host if request.client else "unknown"
    if auth.rate_limited(ip):
        raise HTTPException(429, "尝试次数过多，请 10 分钟后再试")
    if not auth.check_password(body.password):
        auth.record_failure(ip)
        raise HTTPException(401, "密码错误")
    auth.clear_failures(ip)
    token = auth.issue(body.remember)
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=config.SESSION_DAYS * 86400 if body.remember else 12 * 3600,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response):
    auth.revoke(request.cookies.get(auth.COOKIE_NAME, ""))
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


# ------------------------------------------------------------- 启动数据 ----


@router.get("/bootstrap")
def bootstrap():
    return {
        "home": services.home_payload(),
        "libraries": services.list_libraries(),
        "settings": config.load_settings(),
        "favorites": services.favorite_summary(),
        "roots": _roots(),
    }


def _roots() -> list[str]:
    out = []
    try:
        provider = services.provider()
    except Exception:  # noqa: BLE001 数据库不可用时退回原始根目录
        return [r for r in config.ROOTS if os.path.isdir(r)]
    bases = list(config.ROOTS)
    for lib in services.list_libraries():
        bases.append(lib["path"])
    for base in bases:
        try:
            real = provider.resolve(base)
        except PathAccessError:
            continue
        if os.path.isdir(real) and real not in out:
            out.append(real)
    if not out:
        out.append(os.path.abspath(os.sep))
    return out


# ------------------------------------------------------------- 书库 --------


@router.get("/libraries")
def libraries():
    return {"items": services.list_libraries()}


@router.post("/libraries")
def add_library(body: LibraryBody):
    try:
        lib = services.create_library(body.name, body.path, body.type, body.options)
    except (ValueError, PathAccessError) as exc:
        raise HTTPException(400, str(exc)) from exc
    state = scanner.manager.start(lib["id"])
    return {"library": lib, "scan": state.public()}


@router.patch("/libraries/{library_id}")
def patch_library(library_id: int, body: LibraryPatch):
    before = services.get_library(library_id)
    try:
        lib = services.update_library(library_id, body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    result = {"library": lib}
    # 类型变更会清空索引，立刻按新类型重扫，否则页面仍会显示旧的漫画结构。
    if before and before["type"] != lib["type"]:
        try:
            result["scan"] = scanner.manager.restart(lib["id"]).public()
        except ValueError:
            pass
    return result


@router.delete("/libraries/{library_id}")
def remove_library(library_id: int):
    services.delete_library(library_id)
    return {"ok": True}


@router.post("/libraries/{library_id}/scan")
def scan_library(library_id: int):
    try:
        state = scanner.manager.start(library_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return state.public()


@router.get("/libraries/{library_id}/scan")
def scan_status(library_id: int):
    state = scanner.manager.last(library_id)
    if state:
        return state
    return {"status": "idle"}


# ------------------------------------------------------------- 系列 --------


@router.get("/series")
def series_list(
    q: str = "",
    library: int = 0,
    sort: str = "name",
    status: str = "all",
    page: int = 1,
    size: int = 60,
    libType: str = "",
    excludeLibType: str = "",
):
    return services.list_series(q, library, sort, status, page, size, libType, excludeLibType)


@router.get("/hidden-series")
def hidden_series(libType: str = ""):
    """已从书库移除（隐藏）的系列，可在写真页恢复显示。"""
    items = services.list_hidden(libType)
    return {"items": items, "total": len(items)}


@router.get("/series/{series_id}")
def series_detail(series_id: int):
    data = services.get_series(series_id)
    if data is None:
        raise HTTPException(404, "系列不存在")
    return data


@router.put("/series/{series_id}")
def update_series(series_id: int, body: SeriesPatch):
    data = services.update_series_meta(series_id, body.name, body.remark)
    if data is None:
        raise HTTPException(404, "系列不存在")
    return data


INFO_FIELDS = (
    "source", "comicId", "title", "author", "description", "genre", "status",
    "region", "category", "type", "updated", "published", "date", "studio",
    "cover", "coverUrl", "people", "tags", "extra", "remark",
)


def _info_lists(data: dict) -> None:
    for key in ("people", "tags"):
        value = data.get(key)
        if isinstance(value, str):
            data[key] = [x.strip() for x in value.replace("，", ",").split(",") if x.strip()]
        elif not isinstance(value, list):
            data[key] = []


def _series_dir(series_id: int, data: dict | None = None) -> str:
    """返回可写入 info.json 的真实目录（写真系列=工作室目录，而非第一套图）。"""
    return services.info_dir(series_id, data)


def _read_info_file(dir_path: str) -> dict:
    if not dir_path:
        return {}
    try:
        with open(os.path.join(dir_path, "info.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _detect_cover(dir_path: str) -> str:
    try:
        names = os.listdir(dir_path)
    except OSError:
        return ""
    for name in names:
        if naming.is_cover_name(name):
            return name
    return ""


@router.get("/series/{series_id}/info")
def series_info(series_id: int):
    data = services.get_series(series_id, with_books=False)
    if data is None:
        raise HTTPException(404, "系列不存在")
    dir_path = _series_dir(series_id, data)
    info = _read_info_file(dir_path)
    info["format"] = info.get("format") or "comicbox/1"
    info["kind"] = info.get("kind") or ("photo" if data.get("library_type") == "photo" else "comic")
    info["title"] = info.get("title") or data.get("custom_name") or data.get("file_name") or data.get("name") or ""
    info["author"] = info.get("author") or data.get("writer") or ""
    info["description"] = info.get("description") or data.get("summary") or ""
    info["genre"] = info.get("genre") or data.get("genre") or ""
    info["cover"] = info.get("cover") or _detect_cover(dir_path)
    if data.get("library_type") == "photo" and not info.get("people"):
        # 写真系列没有 info.json 时，用各套图的出镜人物预填「人物」
        info["people"] = services.series_models(series_id)
    _info_lists(info)
    info["remark"] = data.get("remark") or ""
    info["name"] = data.get("name") or ""
    info["customName"] = data.get("custom_name") or ""
    # 让前端明确显示 info.json 的落盘位置（写真系列是工作室目录）
    info["dir"] = dir_path
    return info


@router.put("/series/{series_id}/info")
def save_series_info(series_id: int, body: dict):
    data = services.get_series(series_id, with_books=False)
    if data is None:
        raise HTTPException(404, "系列不存在")
    dir_path = _series_dir(series_id, data)
    if not dir_path:
        raise HTTPException(400, "系列目录不可用")

    # 合并原有 info.json，保留网络源等格式中的未知字段
    info = _read_info_file(dir_path)
    for key in INFO_FIELDS:
        if key in body:
            info[key] = body[key]
    _info_lists(info)
    if info.get("kind") != "photo" and not info.get("tags") and info.get("genre"):
        info["tags"] = [x.strip() for x in str(info["genre"]).replace("，", ",").replace("、", ",").split(",") if x.strip()]
    if isinstance(info.get("extra"), str):
        try:
            info["extra"] = json.loads(info["extra"] or "{}")
        except ValueError:
            info["extra"] = {}
    if not isinstance(info.get("extra"), dict):
        info["extra"] = {}
    info.setdefault("format", "comicbox/1")
    info.setdefault("kind", "photo" if data.get("library_type") == "photo" else "comic")
    info["editedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    os.makedirs(dir_path, exist_ok=True)
    tmp = os.path.join(dir_path, "info.json.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(info, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, os.path.join(dir_path, "info.json"))
    except OSError as exc:
        raise HTTPException(500, "写入 info.json 失败：%s" % exc)

    title = str(info.get("title") or "").strip()
    remark = str(body.get("remark") or "").strip()
    author = str(info.get("author") or "").strip()
    summary = str(info.get("description") or "").strip()
    if info.get("kind") == "photo":
        genre = "、".join(info.get("tags") or [])
    else:
        genre = str(info.get("genre") or "").strip()
    services.update_series_meta(
        series_id,
        name=title if title and title != (data.get("file_name") or "") else "",
        remark=remark,
        writer=author,
        summary=summary,
        genre=genre,
    )
    # 封面可能被 info.json 改写：清掉缓存并更新版本号，前端与浏览器一起失效
    services.invalidate(series_id)
    services.touch_series(series_id)
    return info


@router.delete("/series/{series_id}")
def hide_series(series_id: int):
    """从书库移除（只隐藏索引，不删除磁盘文件，重新扫描也不会恢复）。"""
    if services.get_series(series_id, with_books=False) is None:
        raise HTTPException(404, "系列不存在")
    services.set_hidden(series_id, True)
    return {"ok": True}


@router.post("/series/{series_id}/restore")
def restore_series(series_id: int):
    if services.get_series(series_id, with_books=False) is None:
        raise HTTPException(404, "系列不存在")
    services.set_hidden(series_id, False)
    return {"ok": True}


@router.get("/series/{series_id}/cover")
def series_cover(series_id: int, w: int = 420):
    data = services.series_cover(series_id, w)
    if data is None:
        raise HTTPException(404, "没有封面")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ------------------------------------------------------------- 单行本 ------


@router.get("/books/{book_id}")
def book_detail(book_id: int):
    data = services.get_book(book_id)
    if not data:
        raise HTTPException(404, "单行本不存在")
    return data


@router.get("/books/{book_id}/pages")
def book_pages(book_id: int):
    try:
        data = services.book_pages(book_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"无法读取页面: {exc}") from exc
    if not data:
        raise HTTPException(404, "单行本不存在")
    return data


@router.get("/books/{book_id}/pages/{index}")
def book_page(book_id: int, index: int, w: int = 0):
    try:
        data = services.page_bytes(book_id, index, w)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"页面读取失败: {exc}") from exc
    if data is None:
        raise HTTPException(404, "页面不存在")
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/books/{book_id}/thumb")
def book_thumb(book_id: int, w: int = 320):
    data = services.book_thumb(book_id, w)
    if data is None:
        raise HTTPException(404, "没有缩略图")
    # 缩略图按 book_id + 宽度缓存，翻页/返回时可直接命中浏览器缓存，写真墙不再重复下载
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.put("/books/{book_id}/progress")
def save_progress(book_id: int, body: ProgressBody):
    try:
        return services.save_progress(book_id, body.page)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


# ------------------------------------------------------------- 路径 --------


@router.get("/paths/roots")
def path_roots():
    return {"roots": _roots()}


@router.get("/paths/list")
def path_list(path: str = ""):
    roots = _roots()
    if not path:
        path = roots[0] if roots else "/"
    try:
        real = services.safe_path(path)
        entries = services.provider().listdir(real)
    except PathAccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    dirs, files = [], []
    for entry in sorted(entries, key=lambda e: naming.natural_key(e.name)):
        if naming.should_skip(entry.name):
            continue
        if entry.is_dir:
            dirs.append({"name": entry.name, "path": entry.path})
        elif naming.is_supported(entry.name):
            files.append({"name": entry.name, "path": entry.path, "size": entry.size})
    parent = os.path.dirname(real)
    if parent == real:
        parent = ""
    return {"path": real, "parent": parent, "dirs": dirs, "files": files[:200], "roots": roots}


# ------------------------------------------------------------- 设置 --------


@router.get("/settings")
def get_settings():
    return config.load_settings()


@router.put("/settings")
def put_settings(body: SettingsBody):
    patch = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    data = config.save_settings(patch)
    exported = None
    rules = patch.get("networkRules")
    if patch.get("locale"):
        # 切换语言时把对应语言包导出到 data/language，用户可以直接改里面的译名
        try:
            exported = language.export_local(str(patch["locale"]))
        except Exception:  # noqa: BLE001 导出失败不影响语言切换本身
            exported = None
    if isinstance(rules, list):
        try:
            network.remember_rule_states(rules)
        except Exception:  # noqa: BLE001 状态记录失败不影响设置保存
            pass
        # 规则编辑里改了 baseUrl 时，同步「切换网站」的 ruleSites，两处保持一致
        try:
            network.sync_rule_sites(rules)
        except Exception:  # noqa: BLE001 同步失败不影响设置保存
            pass
    if exported is not None:
        # 前端据此提示「已复制到 data/language」，不影响设置本体
        return dict(data, _localeExport=exported)
    return data


@router.get("/stats")
def stats():
    return services.home_payload()["stats"]


# ------------------------------------------------------------ 网络漫画 ----


def _net_error(exc: Exception):
    raise HTTPException(400, str(exc))


@router.get("/network/sources")
def network_sources():
    return {"items": network.list_sources()}


@router.get("/network/health")
def network_health():
    return {"items": network.health()}


@router.post("/network/login/{source_id}")
def network_login(source_id: str):
    """用本地保存的站点账号登录一次，成功返回 ok；凭据不会回传前端。"""
    try:
        source = network.get_source(source_id)
        headers = source._login_headers(raise_on_error=True)
        if not headers:
            return {"ok": False, "message": "该源未配置账号登录"}
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc))


@router.get("/network/search")
def network_search(source: str = "demo", q: str = "", filters: str = ""):
    parsed: dict[str, str] = {}
    if filters:
        parsed = {k: v for k, v in urllib.parse.parse_qsl(filters, keep_blank_values=True)}
    try:
        if source in ("all", "__all"):
            items = network.search_all(q, parsed)
        else:
            items = network.get_source(source).search(q, parsed)
    except network.NetworkError as exc:
        _net_error(exc)
    return {"items": [_net_comic(item) for item in items]}


@router.get("/network/categories")
def network_categories(source: str = ""):
    """某源的动态分类列表（categoryApi），供源列表页渲染分类筛选。"""
    try:
        return {"items": network.get_source(source).categories()}
    except network.NetworkError as exc:
        _net_error(exc)


@router.get("/network/rules")
def network_rules():
    """当前生效的规则源原始 JSON（rules 文件夹 + 用户设置的启停 / 编辑）。"""
    return {"items": network.effective_rules()}


@router.post("/network/reload")
def network_reload(body: NetworkSiteBody):
    """手动重新获取某源资源：重载规则文件并清空该源缓存。"""
    try:
        return {"item": network.reload_source(body.source)}
    except network.NetworkError as exc:
        _net_error(exc)


@router.post("/network/site")
def network_set_site(body: NetworkSiteBody):
    """切换源的网站：探测可用后写入设置，无需进网络源设置。"""
    try:
        return network.set_site(body.source, body.url)
    except network.NetworkError as exc:
        _net_error(exc)


@router.get("/network/detail")
def network_detail(source: str = "demo", id: str = "", refresh: bool = False):
    try:
        src = network.get_source(source)
        if refresh:
            comic = src.detail(id, force=True)
            chapters = src.chapters(id, force=True)
        else:
            # 详情与章节互不依赖，并发取；页面级缓存让两者共享同一次下载
            with ThreadPoolExecutor(max_workers=2) as pool:
                comic_future = pool.submit(src.detail, id)
                chapter_future = pool.submit(src.chapters, id)
                comic = comic_future.result()
                chapters = chapter_future.result()
    except network.NetworkError as exc:
        _net_error(exc)
    return {
        "comic": _net_comic(comic),
        "chapters": [
            {
                "id": c.id,
                "comicId": c.comic_id,
                "name": c.name,
                "number": c.number,
                "order": c.order,
                "pageCount": c.page_count,
                "access": c.access,
            }
            for c in chapters
        ],
    }


@router.get("/network/page")
def network_page(source: str = "demo", comic: str = "", chapter: str = "", order: int = 0, n: int = 0, w: int = 0):
    network.reset_cache_flag()
    try:
        src = network.get_source(source)
        result = src.page_stream(comic, chapter, order, n) if hasattr(src, "page_stream") else None
    except network.NetworkError as exc:
        _net_error(exc)
    if result is None:
        # 内置源（demo）或旧实现走完整字节路径
        try:
            data = network.get_source(source).page(comic, chapter, order, n, w)
        except network.NetworkError as exc:
            _net_error(exc)
        if not data:
            raise HTTPException(404, "页面不存在")
        return Response(
            content=data,
            media_type=_image_type(data),
            headers={
                "Cache-Control": "public, max-age=86400",
                "X-MB-Cache": "hit" if network.last_cache_hit() else "miss",
            },
        )
    data, ctype = result
    headers = {
        "Cache-Control": "public, max-age=86400",
        "X-MB-Cache": "hit" if network.last_cache_hit() else "miss",
    }
    if isinstance(data, bytes):
        if not data:
            raise HTTPException(404, "页面不存在")
        return Response(content=data, media_type=ctype or _image_type(data), headers=headers)
    # 生成器：边下边发，不整块缓冲
    return StreamingResponse(data, media_type=ctype or "image/jpeg", headers=headers)


@router.get("/network/presets")
def network_presets():
    return {"items": network.preset_rules()}


@router.get("/network/pages")
def network_pages(source: str = "demo", comic: str = "", chapter: str = "", order: int = 0):
    try:
        src = network.get_source(source)
        count = src.page_count(comic, chapter, order)
    except network.NetworkError as exc:
        _net_error(exc)
    return {"count": count}


class DownloadChapterBody(BaseModel):
    id: str
    name: str = ""
    order: int = 0
    pageCount: int = 0


class DownloadBody(BaseModel):
    source: str
    comic: str
    title: str = ""
    folder: str = ""
    libraryId: int = 0
    rootPath: str = ""
    chapterPad: int = 0
    pagePad: int = 0
    chapters: list[DownloadChapterBody] = []


class NetworkSiteBody(BaseModel):
    source: str
    url: str


class ProxyTestBody(BaseModel):
    protocol: str = "http"
    host: str = ""
    port: int = 0
    username: str = ""
    password: str = ""
    link: str = ""
    target: str = ""


@router.post("/network/proxy/test")
def network_proxy_test(body: ProxyTestBody):
    """测速代理：用给定配置探测目标地址（默认 Google 204），返回延迟与连通性。"""
    cfg = proxy.ProxyConfig(
        enabled=True,
        protocol=body.protocol,
        host=body.host,
        port=body.port,
        username=body.username,
        password=body.password,
        link=body.link,
    )
    target = body.target.strip() or "https://www.google.com/generate_204"
    return proxy.test_proxy(cfg, target)


@router.post("/network/download")
def network_download(body: DownloadBody):
    try:
        job = downloads.start(
            body.source,
            body.comic,
            body.title,
            [ch.model_dump() for ch in body.chapters],
            body.libraryId,
            body.folder,
            body.rootPath,
            body.chapterPad,
            body.pagePad,
        )
    except (ValueError, network.NetworkError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return downloads.public(job)


@router.get("/network/downloads")
def network_download_list():
    return {"jobs": downloads.list_jobs()}


@router.get("/network/downloaded")
def network_downloaded(source: str = "", comic: str = ""):
    return {"chapters": downloads.downloaded_chapters(source, comic)}


@router.get("/network/download/{job_id}")
def network_download_status(job_id: str):
    job = downloads.get(job_id)
    if not job:
        raise HTTPException(404, "下载任务不存在")
    return downloads.public(job)


def _folder_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _cache_report() -> dict:
    parts = [
        {"key": "covers", "label": "封面缩略图", "bytes": _folder_size(config.COVER_DIR)},
        {"key": "thumbs", "label": "单行本缩略图", "bytes": _folder_size(config.THUMB_DIR)},
        {"key": "network", "label": "网络图片 / 解压缓存", "bytes": _folder_size(config.CACHE_DIR)},
    ]
    return {"total": sum(p["bytes"] for p in parts), "parts": parts}


@router.get("/cache")
def cache_info():
    return _cache_report()


@router.post("/cache/clear")
def cache_clear():
    for folder in (config.COVER_DIR, config.THUMB_DIR, config.CACHE_DIR):
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for name in entries:
            target = os.path.join(folder, name)
            try:
                if os.path.isdir(target):
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    os.remove(target)
            except OSError:
                pass
    return _cache_report()


@router.get("/network/cover")
def network_cover(source: str = "demo", id: str = "", u: str = "", retry: int = 0):
    try:
        src = network.get_source(source)
    except network.NetworkError:
        # 尚未加入的预设源：允许预览其图标 / 封面
        src = network.preset_source(source)
    if src is None:
        raise HTTPException(404, "未知的漫画源")
    try:
        if hasattr(src, "cover_png"):
            data = src.cover_png(id)
        else:
            data = src.cover_bytes(u, fresh=bool(retry))
    except network.NetworkError as exc:
        _net_error(exc)
    if not data:
        raise HTTPException(404, "封面不存在")
    return Response(
        content=data,
        media_type=_image_type(data),
        headers={"Cache-Control": "no-store" if retry else "public, max-age=86400"},
    )


@router.get("/network/test")
def network_test(source: str = "demo"):
    src = network.get_source(source)
    if hasattr(src, "test"):
        return src.test()
    return {"ok": True, "message": "内置源可用"}


# ------------------------------------------------------------- 收藏 --------


class FavoriteBody(BaseModel):
    kind: str
    ref: str
    title: str = ""
    subtitle: str = ""
    cover: str = ""
    payload: dict = {}


@router.get("/favorites")
def favorites_list():
    items = services.list_favorites()
    try:
        name_map = {str(s.get("id")): str(s.get("name") or s.get("id")) for s in network.list_sources()}
    except Exception:  # noqa: BLE001 源列表异常不影响收藏返回
        name_map = {}
    for item in items:
        if item.get("kind") == "network":
            item["sourceName"] = name_map.get(str(item.get("source") or ""), item.get("source") or "")
    return {
        "items": items,
        "counts": {
            "all": len(items),
            "network": sum(1 for i in items if i["kind"] == "network"),
            "series": sum(1 for i in items if i["kind"] == "series"),
        },
    }


@router.post("/favorites/toggle")
def favorites_toggle(body: FavoriteBody):
    try:
        on = services.toggle_favorite(body.kind, body.ref, body.title, body.subtitle, body.cover, body.payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"favorited": on, "key": f"{body.kind}:{body.ref}", "count": services.favorite_count()}


# ------------------------------------------------------------- 界面语言 --------


@router.get("/languages")
def language_list():
    """language 文件夹里可用的语言（data/language 优先，其次项目 language/）。"""
    return {"languages": language.languages(), "default": language.DEFAULT_CODE}


@router.get("/languages/{code}")
def language_pack(code: str):
    data = language.pack(code)
    if data is None:
        raise HTTPException(404, "语言包不存在")
    return data


@router.post("/languages/{code}/export")
def language_export(code: str):
    """把内置语言包复制到 data/language，便于直接编辑译文。"""
    result = language.export_local(code)
    if not result.get("path") and result.get("reason") == "builtin-missing":
        raise HTTPException(404, "内置语言包不存在")
    return result


def _net_comic(item) -> dict:
    return {
        "id": item.id,
        "source": item.source,
        "title": item.title,
        "cover": item.cover,
        "author": item.author,
        "description": item.description,
        "genre": item.genre,
        "status": item.status,
        "region": item.region,
        "category": item.category,
        "type": item.type,
        "updated": item.updated,
        "published": item.published,
    }


def _image_type(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"
