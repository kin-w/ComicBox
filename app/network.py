"""网络漫画源：自定义 HTML 规则体系。

不依赖任何官方漫画服务，源由「URL 模板 + 正则规则」定义，
可适配任意第三方站点（搜索 / 详情 / 章节 / 图片），统一转换为
NetComic / NetChapter DTO，前端与阅读器无需关心具体实现。

规则示例见 type RuleSource；规则文件放在 data/rules 或项目 rules/ 文件夹中，
启用 / 停用状态保存在 data/settings.json 的 networkRules 中。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import html as html_lib
import http.cookiejar
from http.cookies import SimpleCookie
import io
import json
import os
import re
import threading
import time
import zlib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Optional

from . import config, formats, proxy as proxy_mod
from .pipeline import Pipeline
from .scripting import unpack_js

# curl_cffi 可模拟真实 Chrome 的 TLS 指纹，用于绕过 Cloudflare 等以 TLS 指纹
# 拦截非浏览器客户端的站点。可选依赖：未安装时自动回退到 urllib。
try:
    from curl_cffi import requests as cffi_requests

    _HAS_CFFI = True
except Exception:  # pragma: no cover - 依赖缺失或平台无预编译 wheel
    cffi_requests = None
    _HAS_CFFI = False

try:
    from PIL import Image, ImageDraw  # type: ignore
except Exception:  # pragma: no cover
    Image = ImageDraw = None

# 详情 / 章节缓存：站点目录更新不快，重复进入同一作品时不必重新抓整页。
# 磁盘缓存让进程重启后依然秒开；内存缓存让「详情 + 章节」两个请求共享同一次下载。
INFO_CACHE_TTL = int(os.environ.get("COMIC_NET_INFO_TTL", "21600"))
INFO_MEM_TTL = int(os.environ.get("COMIC_NET_INFO_MEM_TTL", "1800"))
PAGE_CACHE_TTL = int(os.environ.get("COMIC_NET_HTML_TTL", "180"))


class NetworkError(Exception):
    pass


@dataclass
class NetComic:
    id: str
    source: str
    title: str
    cover: str = ""
    author: str = ""
    description: str = ""
    genre: str = ""
    status: str = ""
    region: str = ""
    category: str = ""
    type: str = ""
    updated: str = ""    # 最近更新时间
    published: str = ""  # 作品发布时间/上架时间


@dataclass
class NetChapter:
    id: str
    comic_id: str
    name: str
    number: str = ""
    order: int = 0
    page_count: int = 0
    access: str = ""  # "" 未知 | "paid" 收费 | "free" 免费


class NetworkSource:
    id = "base"
    name = "未知源"
    kind = "builtin"  # builtin | rule
    supports_search = True

    def search(self, query: str, filters: Optional[dict] = None) -> list[NetComic]:
        raise NotImplementedError

    def detail(self, comic_id: str, force: bool = False) -> NetComic:
        raise NotImplementedError

    def chapters(self, comic_id: str, force: bool = False) -> list[NetChapter]:
        raise NotImplementedError

    def pages(self, comic_id: str, chapter_id: str) -> list[str]:
        return []

    def page_count(self, comic_id: str, chapter_id: str, order: int = 0) -> int:
        return 0

    def page(self, comic_id: str, chapter_id: str, order: int, index: int, width: int = 0) -> bytes:
        raise NotImplementedError

    def cover_bytes(self, url: str, fresh: bool = False) -> Optional[bytes]:
        return None

    def info(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "supportsSearch": self.supports_search,
            "configured": True,
            "meta": getattr(self, "meta", {}),
        }


# --------------------------------------------------------------- 演示源 ----


def _hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


class DemoSource(NetworkSource):
    """离线可用：按 Suwayomi 的条漫 / 页漫两种形态生成示例内容。"""

    id = "demo"
    name = "离线演示源"
    kind = "builtin"
    meta = {
        "regions": ["内地漫画", "日韩漫画"],
        "statuses": ["连载中", "已完结"],
        "categories": ["热血", "冒险", "奇幻"],
        "types": ["条漫", "页漫"],
    }

    ITEMS = [
        {
            "id": "starsea",
            "title": "Star Sea Traveler",
            "cn": "星海旅人",
            "author": "ComicBox Demo",
            "genre": "科幻,冒险",
            "status": "连载中",
            "color": "#4b5bd6",
            "accent": "#ef6f9b",
            "ratio": (900, 1600),
            "description": "竖屏条漫示例：少女驾驶旧式飞船穿越星海，寻找失落的航线。用于验证条漫模式的连续滚动、懒加载与进度记录。",
            "chapters": [
                ("starsea-1", "第 1 话 · 启航", "1", 10),
                ("starsea-2", "第 2 话 · 潮汐港", "2", 8),
                ("starsea-3", "第 3 话 · 静默信标", "3", 12),
            ],
        },
        {
            "id": "swordpoem",
            "title": "Sword & Poem",
            "cn": "剑与诗",
            "author": "ComicBox Demo",
            "genre": "奇幻,武侠",
            "status": "已完结",
            "color": "#2f8f7a",
            "accent": "#e9a23b",
            "ratio": (1000, 1450),
            "description": "页漫示例：游侠在旧城留下的一页诗稿。用于验证单页、双页与页面适配。",
            "chapters": [
                ("swordpoem-1", "第 1 话 · 旧城门", "1", 8),
                ("swordpoem-2", "第 2 话 · 无字碑", "2", 6),
            ],
        },
    ]

    def _find(self, comic_id: str) -> dict:
        for item in self.ITEMS:
            if item["id"] == comic_id:
                return item
        raise NetworkError("演示漫画不存在")

    def _dto(self, item: dict) -> NetComic:
        return NetComic(
            id=item["id"],
            source=self.id,
            title=item["cn"],
            cover=f"/api/network/cover?source=demo&id={item['id']}",
            author=item["author"],
            description=item["description"],
            genre=item["genre"],
            status=item["status"],
            region=item.get("region", ""),
            category=item.get("category", item["genre"]),
            type=item.get("type", ""),
        )

    def search(self, query: str, filters: Optional[dict] = None) -> list[NetComic]:
        q = (query or "").strip().lower()
        filters = filters or {}
        status = str(filters.get("status") or "")
        genre = str(filters.get("genre") or "")
        items = []
        for item in self.ITEMS:
            if q and q not in item["cn"].lower() and q not in item["title"].lower():
                continue
            if status and item.get("status") != status:
                continue
            if genre and genre not in str(item.get("genre") or "").split(","):
                continue
            items.append(self._dto(item))
        return items

    def info(self) -> dict:
        data = super().info()
        data["filters"] = [
            {"label": "状态", "key": "status", "options": [
                {"label": "全部", "value": ""},
                {"label": "连载中", "value": "连载中"},
                {"label": "已完结", "value": "已完结"},
            ]},
            {"label": "题材", "key": "genre", "options": [
                {"label": "全部", "value": ""},
                {"label": "科幻", "value": "科幻"},
                {"label": "冒险", "value": "冒险"},
                {"label": "奇幻", "value": "奇幻"},
                {"label": "武侠", "value": "武侠"},
            ]},
        ]
        return data

    def detail(self, comic_id: str, force: bool = False) -> NetComic:
        return self._dto(self._find(comic_id))

    def chapters(self, comic_id: str, force: bool = False) -> list[NetChapter]:
        item = self._find(comic_id)
        return [
            NetChapter(
                id=cid,
                comic_id=comic_id,
                name=name,
                number=number,
                order=order,
                page_count=pages,
            )
            for order, (cid, name, number, pages) in enumerate(item["chapters"])
        ]

    def _chapter(self, comic_id: str, chapter_id: str) -> tuple[dict, tuple]:
        item = self._find(comic_id)
        for order, (cid, name, number, pages) in enumerate(item["chapters"]):
            if cid == chapter_id:
                return item, (cid, name, number, pages)
        raise NetworkError("章节不存在")

    def page_count(self, comic_id: str, chapter_id: str, order: int = 0) -> int:
        return self._chapter(comic_id, chapter_id)[1][3]

    # ---- 图片生成 ----
    def cover_png(self, comic_id: str) -> bytes:
        item = self._find(comic_id)
        key = f"demo-cover-{comic_id}-v1"
        cached = _cache_read(key)
        if cached:
            return cached
        if Image is None:
            raise NetworkError("缺少 Pillow")
        base = _hex_rgb(item["color"])
        accent = _hex_rgb(item["accent"])
        w, h = 600, 800
        im = Image.new("RGB", (w, h), base)
        draw = ImageDraw.Draw(im)
        for i in range(h):
            t = i / h
            draw.line(
                [(0, i), (w, i)],
                fill=(
                    int(base[0] * (1 - t) + accent[0] * t * 0.55),
                    int(base[1] * (1 - t) + accent[1] * t * 0.55),
                    int(base[2] * (1 - t) + accent[2] * t * 0.55),
                ),
            )
        for r in range(90, 340, 46):
            draw.ellipse([w - r - 90, h // 2 - r, w + r - 90, h // 2 + r], outline=(255, 255, 255), width=2)
        draw.rectangle([46, 46, w - 46, h - 46], outline=(255, 255, 255), width=3)
        draw.text((64, 74), item["title"].upper(), fill=(255, 255, 255))
        draw.text((64, h - 118), item["cn"], fill=(255, 255, 255))
        draw.text((64, h - 92), "ComicBox Demo", fill=(235, 235, 245))
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=88)
        data = out.getvalue()
        _cache_write(key, data)
        return data

    def page(self, comic_id: str, chapter_id: str, order: int, index: int, width: int = 0) -> bytes:
        item, chapter = self._chapter(comic_id, chapter_id)
        pages = chapter[3]
        if index < 0 or index >= pages:
            raise NetworkError("页码超出范围")
        key = f"demo-page-{comic_id}-{chapter_id}-{index}-v1"
        cached = _cache_read(key)
        if cached:
            return cached
        if Image is None:
            raise NetworkError("缺少 Pillow")
        base = _hex_rgb(item["color"])
        accent = _hex_rgb(item["accent"])
        w, h = item["ratio"]
        im = Image.new("RGB", (w, h), (18, 18, 26))
        draw = ImageDraw.Draw(im)
        band = h // 7
        for i in range(h):
            t = i / h
            draw.line(
                [(0, i), (w, i)],
                fill=(
                    int(base[0] * (0.35 + 0.5 * t)),
                    int(base[1] * (0.35 + 0.45 * t)),
                    int(base[2] * (0.4 + 0.4 * t)),
                ),
            )
        draw.rectangle([40, 40, w - 40, h - 40], outline=(255, 255, 255), width=4)
        draw.ellipse([w // 2 - 250, h // 2 - 250, w // 2 + 250, h // 2 + 250], outline=accent, width=6)
        draw.text((70, 80), f"{item['title'].upper()}", fill=(255, 255, 255))
        draw.text((70, 116), f"{chapter[1]}  ·  PAGE {index + 1:02d}", fill=(255, 255, 255))
        draw.text((70, h - 120), f"{index + 1} / {pages}", fill=(240, 240, 250))
        for k in range(3):
            y = band * (k + 1) + 120
            draw.rounded_rectangle([70, y, w - 70, y + 90], radius=18, outline=(255, 255, 255), width=2)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=85)
        data = out.getvalue()
        _cache_write(key, data)
        return data


# --------------------------------------------------------- 自定义规则源 ----


DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
IMG_FALLBACK = re.compile(
    r"""(?:data-src|data-original|data-lazy-src|src)\s*=\s*["']"""
    r"""([^"']+\.(?:jpe?g|png|webp|gif|avif)(?:\?[^"']*)?)["']""",
    re.I,
)

# 带 Cookie 的会话：部分站点先访问首页后才放行详情/搜索，并会拦截高频请求
_COOKIE_JAR = http.cookiejar.CookieJar()
# 显式清空环境代理：代理只由 settings 的全局/单源配置决定，避免宿主机
# HTTP_PROXY 把本应直连的站点（如 wnacg）强行送进不可用的隧道。
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(_COOKIE_JAR)
)

# 代理 opener 缓存：key = 代理配置指纹，value = (opener, error)。避免每次请求都重建 opener。
_opener_cache: dict[str, tuple] = {}
_opener_lock = threading.Lock()


def _proxy_for_source(source_id: str = "") -> Optional[proxy_mod.ProxyConfig]:
    """解析某源实际生效的代理：单源代理优先，未配置则回退全局代理。"""
    settings = config.load_settings()
    per_source = settings.get("sourceProxy") or {}
    entry = per_source.get(source_id) if source_id else None
    if isinstance(entry, dict):
        cfg = proxy_mod.ProxyConfig.from_dict(entry)
        if cfg.enabled and cfg.valid():
            return cfg
    global_cfg = proxy_mod.ProxyConfig.from_dict(settings.get("proxy"))
    if global_cfg.enabled and global_cfg.valid():
        return global_cfg
    return None


def _opener_for(source_id: str = "") -> object:
    """返回该源应使用的 urllib opener（无代理时用全局默认 opener）。"""
    try:
        proxy = _proxy_for_source(source_id)
    except proxy_mod.ProxyError:
        # 代理配置有问题时回退直连，避免整个源不可用
        return _OPENER
    if not proxy:
        return _OPENER
    key = json.dumps(proxy.to_dict(), sort_keys=True)
    with _opener_lock:
        cached = _opener_cache.get(key)
        if cached is not None:
            opener, err = cached
            if err is None:
                return opener
    try:
        handlers = proxy_mod.proxy_handlers(proxy)
        handlers.insert(0, urllib.request.HTTPCookieProcessor(_COOKIE_JAR))
        opener = urllib.request.build_opener(*handlers)
        with _opener_lock:
            _opener_cache[key] = (opener, None)
        return opener
    except proxy_mod.ProxyError as exc:
        with _opener_lock:
            _opener_cache[key] = (_OPENER, str(exc))
        return _OPENER


def _browser_headers(referer: str = "") -> dict:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        # 漫画站详情页常有近 1MB HTML，声明 gzip 后通常只剩几十 KB
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Connection": "keep-alive",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _decompress(raw: bytes, encoding: str) -> bytes:
    """urllib 不会自动解压，声明 gzip 后这里手动还原。"""
    if not raw or not encoding:
        return raw
    try:
        if "gzip" in encoding:
            return gzip.decompress(raw)
        if "deflate" in encoding:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, zlib.error):
        # 站点声明了压缩但内容其实是原文（或已损坏），按原样返回，交给解码环节处理
        return raw
    return raw


def _unescape_text(value: str) -> str:
    """HTML 实体解码；部分站点会把实体二次转义（&amp;#40;），解两层。"""
    text = html_lib.unescape(str(value or ""))
    for token in ("&#", "&lt;", "&gt;", "&quot;", "&amp;"):
        if token in text:
            text = html_lib.unescape(text)
            break
    return text


def _cover_url(source_id: str, url: str) -> str:
    return (
        "/api/network/cover?source="
        + urllib.parse.quote(source_id, safe="")
        + "&u="
        + urllib.parse.quote(url, safe="")
    )


def _plain_text(value) -> str:
    """接口字段转纯文本：搜索结果常带 <em class="keyword"> 高亮标签。"""
    text = html_lib.unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", "", text)
    return re.sub(r"\s+", " ", text).strip()


# 包子漫画系列站点的章节图片经过前端脚本混淆，这里按其解码算法还原
def _api_json(text: str, api: dict):
    """接口返回 JSON 前的固定前后缀由规则声明（如 JS 变量赋值）。"""
    raw = str(text or "").strip()
    prefix = str(api.get("jsonPrefix") or "")
    suffix = str(api.get("jsonSuffix") or "")
    if prefix and raw.startswith(prefix):
        raw = raw[len(prefix):]
    if suffix and raw.endswith(suffix):
        raw = raw[:-len(suffix)]
    return json.loads(raw)


RUMANHUA_KEYS = (
    "smkhy258", "smkd95fv", "md496952", "cdcsdwq", "vbfsa256",
    "cawf151c", "cd56cvda", "8kihnt9", "dso15tlo", "5ko6plhy",
)


def _rumanhua_pages(text: str) -> list[str]:
    """如漫画真实图片列表：__c0rst96 经异或 + 自定义 base64 后是 JSON URL 数组。

    页面里的 data-src 是章末推荐位，不是正文图片，不能用 pagePattern。
    """
    raw = ""
    found = re.search(r'__c0rst96\s*=\s*["\']([^"\']+)', str(text or ""))
    if found:
        raw = found.group(1)
    else:
        packed = re.search(r"eval\(function\(p,a,c,k,e,d\)[\s\S]*?\}\)\)", str(text or ""))
        if packed:
            unpacked = unpack_js(packed.group(0))
            found = re.search(r'__c0rst96\s*=\s*["\']([^"\']+)', unpacked)
            if found:
                raw = found.group(1)
    if not raw:
        return []
    for key in RUMANHUA_KEYS:
        try:
            mid = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("latin-1")
            mixed = "".join(chr(ord(ch) ^ ord(key[i % len(key)])) for i, ch in enumerate(mid))
            data = base64.b64decode(mixed + "=" * (-len(mixed) % 4)).decode("utf-8")
            items = json.loads(data)
        except Exception:
            continue
        if isinstance(items, list):
            out = [str(item) for item in items if isinstance(item, str) and item.strip()]
            if out:
                return [("https:" + item if item.startswith("//") else item) for item in out]
    return []


def _pick_path(node, path: str):
    """按 a.b.c 读取嵌套字典字段。"""
    cur = node
    for part in str(path or "").split("."):
        if not part or not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _join_names(value) -> str:
    """把对象数组（如 komiic 的 authors:[{name}] / categories:[{name}]）拼成顿号分隔文本。"""
    if not isinstance(value, (list, tuple)):
        return "" if value is None else str(value)
    parts: list[str] = []
    for v in value:
        if v in (None, ""):
            continue
        if isinstance(v, dict):
            name = v.get("name") or v.get("title") or v.get("label")
            if name:
                parts.append(str(name))
            continue
        parts.append(str(v))
    return "、".join(parts)


META_KEYS = ("regions", "categories", "types", "statuses")


def _rule_meta(rule: dict) -> dict:
    """规则元数据：既支持旧的 regions/categories/types/statuses，
    也支持按站点筛选项顺序声明的 groups（[{label, values}]）。"""
    raw = rule.get("meta")
    source = raw if isinstance(raw, dict) else {}
    out = {}
    for key in META_KEYS:
        values = source.get(key) or []
        if isinstance(values, list):
            out[key] = [str(v).strip() for v in values if str(v).strip()]
        else:
            out[key] = []
    groups = source.get("groups")
    if isinstance(groups, list):
        cleaned = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            label = str(group.get("label") or "").strip()
            values = group.get("values") or []
            values = [str(v).strip() for v in values if str(v).strip()] if isinstance(values, list) else []
            if label and values:
                cleaned.append({"label": label, "values": values})
        if cleaned:
            out["groups"] = cleaned
    return out


def _is_stale_favicon(logo: str, base: str, sites: Optional[list] = None) -> bool:
    """logo 是「已切换掉的镜像站」的 /favicon.ico 时，才视为旧图标。

    只在 logo 的域名命中规则 sites 里的其它镜像域名时才判定为过期；
    CDN / 静态资源域名（如 webtoons-static、css99tel）虽然也以
    /favicon.ico 结尾，但仍是当前站点的有效图标，不能清空。
    """
    if not logo or not base:
        return False
    parts = urllib.parse.urlsplit(logo)
    if not parts.path.lower().endswith("/favicon.ico"):
        return False
    base_host = urllib.parse.urlsplit(base).netloc.lower()
    logo_host = parts.netloc.lower()
    if not logo_host or not base_host or logo_host == base_host:
        return False
    mirror_hosts = set()
    for site in sites or []:
        try:
            mirror_hosts.add(urllib.parse.urlsplit(str(site)).netloc.lower())
        except ValueError:
            continue
    return logo_host in mirror_hosts


class RuleSource(NetworkSource):
    """通用 HTML 规则源：用 URL 模板 + 正则适配任意第三方漫画站点。

    规则为 JSON 对象，字段说明：
      id              必填，源标识（英文/数字）
      name            源名称
      baseUrl         必填，站点根地址
      searchPath      搜索地址模板，{q} 为关键词（占位符会 URL 编码）
      listPath        无关键词时的列表页
      listPattern     列表项正则，命名分组：id/title/cover（可用 href、name 别名）
      detailPattern   详情页正则，命名分组：title/cover/author/description/status（可选）
      chaptersPath    章节页地址模板，默认 {id}（id 为漫画详情页 URL）
      chapterPattern  章节项正则，命名分组：id/name（可用 href/title 别名）
      pagesPath       阅读页地址模板，默认 {chapter}（chapter 为章节 URL）
      pagePattern     图片地址正则，命名分组 src（可选，缺省自动提取图片链接）
      charset         页面编码，默认自动识别（utf-8 / gb18030 兜底）
      headers         附加请求头，如 {"Referer": "https://example.com/"}
    """

    kind = "rule"
    supports_search = True

    def __init__(self, rule: dict):
        if not isinstance(rule, dict):
            raise NetworkError("规则格式错误，应为 JSON 对象")
        self.rule = rule
        self.id = str(rule.get("id") or "").strip()
        self.name = str(rule.get("name") or self.id or "自定义源").strip()
        base = str(rule.get("baseUrl") or "").strip().rstrip("/")
        if not self.id or not base:
            raise NetworkError("规则必须包含 id 与 baseUrl")
        if not re.match(r"^https?://", base):
            base = "http://" + base
        self.base = base
        # 同一套模板的镜像站（sites 字段）：主站故障时自动切换，避免整源不可用
        self._mirrors = self._collect_mirrors(base)
        self._failover_note = ""
        self._items: dict[str, NetComic] = {}
        self._pages_cache: dict[str, tuple[float, list[str]]] = {}
        self._mid_cache: dict[str, tuple[float, str]] = {}
        # 动态认证 header 缓存（如 mojoin 的 uuid）：预请求一次，短时间内复用
        self._auth_cache: dict[str, tuple[float, dict[str, str]]] = {}
        self._auth_lock = threading.Lock()
        self._auth_fetching = False
        # 站点账号登录凭证缓存（按源 id），由 rules 的 login 规则 + settings.siteAccounts 驱动
        self._login_cache: dict[str, tuple[float, dict[str, str]]] = {}
        # 多域名登录时按 host 保存各自的 Cookie，请求时按目标域名注入
        self._login_cookie_map: dict[str, str] = {}
        self._login_lock = threading.Lock()
        # 详情/章节短期缓存：重复进入同一漫画时直接返回，避免多次请求远程站点
        self._detail_cache: dict[str, tuple[float, NetComic]] = {}
        self._chapters_cache: dict[str, tuple[float, list[NetChapter]]] = {}
        # 页面级缓存：详情页与章节页往往就是同一个 URL（如腾讯），合并成一次下载；
        # 并发请求同一页面时由 _inflight 去重，避免两个线程各下载一份。
        self._html_cache: dict[str, tuple[float, str]] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._fetch_lock = threading.Lock()
        # 搜索/列表结果缓存：站点搜索接口不稳时，同一条件不会反复打过去
        self._search_cache: dict[tuple, tuple[float, list[NetComic]]] = {}
        # 动态分类缓存（categoryApi）：按源 id 缓存分类列表
        self._categories_cache: dict[str, tuple[float, list[dict]]] = {}

    @staticmethod
    def _cache_put(store: dict, key: str, value, limit: int = 200) -> None:
        store[key] = (time.time(), value)
        if len(store) > limit:
            for stale in sorted(store, key=lambda k: store[k][0])[: max(1, limit // 2)]:
                store.pop(stale, None)

    # ------------------------------------------------------------ 信息 ----
    def info(self) -> dict:
        raw = self.rule.get("meta")
        meta = raw if isinstance(raw, dict) else {}
        base = str(self.rule.get("baseUrl") or self.base or "").strip().rstrip("/")
        site = str(meta.get("site") or self.base).strip()
        logo = str(meta.get("logo") or "").strip()
        # 图标以规则 JSON 的 meta.logo 为准；仅当它是旧站点的 /favicon.ico
        # 而当前 baseUrl 已切换到其它站点时，才改用新站点的 favicon。
        if logo and _is_stale_favicon(logo, base, self.rule.get("sites")):
            logo = ""
        if not logo and base:
            logo = base + "/favicon.ico"
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "supportsSearch": bool(self.rule.get("searchPath") or self.rule.get("listPath") or self.rule.get("searchApi")),
            "supportsCategories": bool(self.rule.get("categoryApi")),
            "configured": True,
            "url": self.base,
            "official": bool(meta.get("official")),
            "site": site,
            "logo": logo,
            "meta": _rule_meta(self.rule),
            "filters": self.rule.get("filters") or [],
            "combineFilters": bool(self.rule.get("combineFilterPaths")),
            "multiFilters": bool(self.rule.get("multiSelect")),
            "version": self.rule.get("version"),
            "note": str(self.rule.get("note") or "").strip(),
            "readBlocked": str(self.rule.get("readBlocked") or "").strip(),
            "sites": [str(s) for s in (self.rule.get("sites") or []) if str(s).strip()],
        }

    # ------------------------------------------------------------ 请求 ----
    @staticmethod
    def _norm_base(value: str) -> str:
        raw = str(value or "").strip().rstrip("/")
        if not raw:
            return ""
        if not re.match(r"^https?://", raw, re.I):
            raw = "https://" + raw
        return raw

    def _collect_mirrors(self, base: str) -> list[str]:
        out = [base]
        for item in self.rule.get("sites") or []:
            norm = self._norm_base(item)
            if norm and norm not in out:
                out.append(norm)
        return out

    @staticmethod
    def _host_of(url: str) -> str:
        try:
            return (urllib.parse.urlsplit(url).netloc or "").lower()
        except ValueError:
            return ""

    def _retarget(self, url: str, base: str) -> str:
        """把 URL 的站点换成另一个镜像，路径与查询保持原样。"""
        parts = urllib.parse.urlsplit(url)
        target = urllib.parse.urlsplit(base)
        return urllib.parse.urlunsplit(
            (target.scheme, target.netloc, parts.path, parts.query, parts.fragment)
        )

    def _abs(self, value: str) -> str:
        value = html_lib.unescape(str(value or "").strip())
        # JSON 内联数据里的斜杠常被转义为 \/，归一化后再拼接
        value = value.replace("\\/", "/")
        if not value:
            return ""
        if value.startswith("//"):
            # 部分站点图片地址写成 ////host/path（四个斜杠），归一化为 https://host/path
            value = "https://" + value.lstrip("/")
        if re.match(r"^https?://", value, re.I):
            # 链接来自旧镜像（如切换网站后仍存着 60ti 的地址）时跟随当前站点
            host = self._host_of(value)
            base_host = self._host_of(self.base)
            if host and base_host and host != base_host:
                for mirror in self._mirrors:
                    if self._host_of(mirror) == host:
                        return self._retarget(value, self.base)
            return value
        return urllib.parse.urljoin(self.base + "/", value)

    def _tpl(self, template: str, **kwargs) -> str:
        out = str(template)
        for key, value in kwargs.items():
            token = "{" + key + "}"
            # q 用于 URL 需要编码；qRaw 用于 JSON 请求体等需要原样文本的场景
            text = urllib.parse.quote(str(value), safe="") if key == "q" else str(value)
            out = out.replace(token, text)
        return out

    @staticmethod
    def _page_key(url: str, extra: Optional[dict], method: str, body: str) -> str:
        tag = ""
        if extra:
            try:
                tag = hashlib.sha1(
                    json.dumps(extra, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()[:8]
            except (TypeError, ValueError):
                tag = ""
        body_tag = hashlib.sha1(body.encode("utf-8")).hexdigest()[:8] if body else ""
        return "%s %s %s %s" % ((method or "GET").upper(), url, tag, body_tag)

    def _fetch_page(self, url: str, referer: str = "", extra: Optional[dict] = None,
                    method: str = "", body: str = "") -> str:
        """页面级缓存 + 并发去重。

        详情页和章节页在多数源里是同一个 URL（腾讯、看漫画等），分开取会下载两遍整页。
        这里按 URL 缓存几分钟，并用 _inflight 让并发请求排队等同一次下载。
        """
        if PAGE_CACHE_TTL <= 0 or (method or "GET").upper() != "GET":
            return self._fetch_url(url, referer, extra, method, body)
        key = self._page_key(url, extra, method, body)
        hit = self._html_cache.get(key)
        if hit and hit[1] and time.time() - hit[0] < PAGE_CACHE_TTL:
            return hit[1]
        with self._fetch_lock:
            hit = self._html_cache.get(key)
            if hit and hit[1] and time.time() - hit[0] < PAGE_CACHE_TTL:
                return hit[1]
            event = self._inflight.get(key)
            owner = event is None
            if owner:
                event = threading.Event()
                self._inflight[key] = event
        if not owner and event is not None:
            # 另一个线程正在下载同一页面：等它把结果写进缓存
            event.wait(timeout=45)
            hit = self._html_cache.get(key)
            if hit and hit[1]:
                return hit[1]
            return self._fetch_url(url, referer, extra, method, body)
        text = ""
        try:
            text = self._fetch_url(url, referer, extra, method, body)
            return text
        finally:
            with self._fetch_lock:
                if text:
                    self._html_cache[key] = (time.time(), text)
                    if len(self._html_cache) > 60:
                        stale = sorted(self._html_cache, key=lambda k: self._html_cache[k][0])
                        for old in stale[:30]:
                            self._html_cache.pop(old, None)
                self._inflight.pop(key, None)
            event.set()

    def _headers(self, referer: str = "") -> dict:
        headers = _browser_headers(referer or self.base + "/")
        extra = self.rule.get("headers")
        if isinstance(extra, dict):
            headers.update({str(k): str(v) for k, v in extra.items()})
        # 动态认证 header（如 mojoin 的 uuid）：规则 apiAuth 声明的预请求结果注入这里
        auth = self._auth_headers()
        if auth:
            headers.update(auth)
        # 独立 cookie 字段（如 cf_clearance 绕过 Cloudflare）；优先级低于显式 headers.Cookie
        cookie = str(self.rule.get("cookie") or "").strip()
        if cookie and "Cookie" not in headers:
            headers["Cookie"] = cookie
        return headers

    def _api_auth_headers(self) -> dict:
        """规则 apiAuth 声明的动态认证：预请求一个接口，把响应字段写入 header。

        例（mojoin）：GET /comics/guest 返回 {"data":"<uuid>"}，注入 header `uuid`。
        结果按 ttl 缓存，避免每个请求都重复预取。
        """
        spec = self.rule.get("apiAuth")
        if not isinstance(spec, dict):
            return {}
        url = str(spec.get("url") or "").strip()
        if not url:
            return {}
        ttl = float(spec.get("ttl") or 1800)
        hit = self._auth_cache.get(url)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        # 重入保护：预取请求内部会再次触发 _headers -> _auth_headers，
        # 必须在获取锁之前检查，否则同线程二次 acquire 会死锁
        if self._auth_fetching:
            return {}
        with self._auth_lock:
            hit = self._auth_cache.get(url)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            if self._auth_fetching:
                return {}
            self._auth_fetching = True
            try:
                method = str(spec.get("method") or "GET").upper()
                body = str(spec.get("body") or "")
                # 直接走 _fetch_url（绕过 _headers），避免递归；预取请求本身无需 auth header
                text = self._fetch_url(url, referer=self.base + "/", method=method, body=body)
                data = json.loads(text)
            except Exception:  # noqa: BLE001 - 预取失败不影响后续请求，静默降级
                return {}
            finally:
                self._auth_fetching = False
            field = str(spec.get("field") or "data")
            value = _pick_path(data, field)
            if value is None:
                return {}
            header = str(spec.get("header") or "Authorization")
            result = {header: str(value)}
            self._auth_cache[url] = (time.time(), result)
            return result

    def _site_account(self) -> dict:
        """读取用户为该源保存的账号（settings.siteAccounts），规则与代码均不含凭据。"""
        try:
            accounts = config.load_settings().get("siteAccounts") or {}
        except Exception:  # noqa: BLE001
            return {}
        entry = accounts.get(self.id) if isinstance(accounts, dict) else None
        if not isinstance(entry, dict):
            return {}
        if not str(entry.get("username") or "").strip() or not str(entry.get("password") or ""):
            return {}
        return entry

    def _login_headers(self, raise_on_error: bool = False) -> dict:
        """按 rules 中声明的 login 流程登录，把凭证注入后续请求。

        账号密码来自用户设置；返回值按 ttl 缓存。login.sites 可声明多个域名，
        逐个登录并合并凭证（如 Komiic 的 .com / .cc）。登录失败时默认降级为
        游客访问（短暂缓存空结果），避免账号失效导致整个源无法浏览；只有界面
        主动测试登录时才抛出异常提示用户。
        """
        spec = self.rule.get("login")
        if not isinstance(spec, dict):
            return {}
        sites = spec.get("sites")
        if isinstance(sites, list) and sites:
            targets = [s for s in sites if isinstance(s, dict) and s.get("url")]
        elif str(spec.get("url") or "").strip():
            targets = [spec]
        else:
            return {}
        account = self._site_account()
        if not account:
            return {}
        ttl = float(spec.get("ttl") or 1800)
        hit = self._login_cache.get(self.id)
        if not raise_on_error and hit and time.time() - hit[0] < ttl:
            return hit[1]
        with self._login_lock:
            hit = self._login_cache.get(self.id)
            if not raise_on_error and hit and time.time() - hit[0] < ttl:
                return hit[1]
            method = str(spec.get("method") or "POST").upper()
            body = str(spec.get("body") or "")
            body = (body.replace("{username}", str(account.get("username") or ""))
                        .replace("{password}", str(account.get("password") or "")))
            cookies: list[str] = []
            result: dict[str, str] = {}
            last_error = "站点未返回凭证"
            for site in targets:
                url = str(site.get("url") or "")
                host = urllib.parse.urlsplit(url).netloc
                origin = str(site.get("origin") or urllib.parse.urlsplit(url).scheme + "://" + host)
                headers = {
                    "User-Agent": _browser_headers(origin + "/").get("User-Agent", ""),
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": "application/json",
                    "Referer": str(site.get("referer") or origin + "/"),
                    "Origin": origin,
                }
                extra = site.get("headers") or spec.get("headers")
                if isinstance(extra, dict):
                    headers.update({str(k): str(v) for k, v in extra.items()})
                request = urllib.request.Request(
                    url, data=body.encode("utf-8") if body else None,
                    headers=headers, method=method,
                )
                try:
                    with _opener_for(self.id).open(request, timeout=25) as resp:
                        raw = resp.read()
                        set_cookies = resp.headers.get_all("Set-Cookie") or []
                except Exception as exc:  # noqa: BLE001
                    last_error = "站点登录请求失败：" + str(exc)[:100]
                    continue
                token_path = str(site.get("tokenField") or spec.get("tokenField") or "")
                if token_path:
                    try:
                        token = _pick_path(json.loads(raw.decode("utf-8", "ignore")), token_path)
                    except (ValueError, TypeError):
                        token = None
                    if token not in (None, ""):
                        result[str(site.get("header") or spec.get("header") or "Authorization")] = (
                            str(site.get("prefix") or spec.get("prefix") or "") + str(token)
                        )
                else:
                    site_pairs: list[str] = []
                    for item in set_cookies:
                        jar = SimpleCookie()
                        try:
                            jar.load(item)
                        except Exception:  # noqa: BLE001
                            continue
                        for key, morsel in jar.items():
                            if morsel.value:
                                pair = f"{key}={morsel.value}"
                                site_pairs.append(pair)
                                if pair not in cookies:
                                    cookies.append(pair)
                    if site_pairs:
                        self._login_cookie_map[host] = "; ".join(site_pairs)
                    else:
                        last_error = "账号或密码错误，或站点未返回凭证"
            if cookies:
                result["Cookie"] = "; ".join(cookies)
            if not result:
                self._login_cache[self.id] = (time.time(), {})
                if raise_on_error:
                    raise NetworkError("站点登录失败：" + last_error)
                return {}
            self._login_cache[self.id] = (time.time(), result)
            return result

    def _auth_headers(self) -> dict:
        """合并 apiAuth 动态 header 与站点账号登录凭证。"""
        out = self._api_auth_headers()
        out.update(self._login_headers())
        return out

    def _host_login_cookie(self, url: str) -> str:
        """多域名登录时，取目标域名自己的 Cookie 覆盖合并 Cookie。"""
        if not self._login_cookie_map:
            return ""
        return self._login_cookie_map.get(urllib.parse.urlsplit(str(url)).netloc, "")

    def _fetch(self, path: str, referer: str = "", extra: Optional[dict] = None,
               method: str = "", body: str = "", binary: bool = False) -> str:
        url = self._abs(path)
        if not re.match(r"^https?://", url):
            raise NetworkError("规则中的地址无效：" + url)
        tried = {self._host_of(url)}
        while True:
            try:
                # 二进制资源（如索引文件）不走文本解码与页面缓存
                if binary:
                    return self._fetch_url(url, referer, extra, method, body, binary=True)
                return self._fetch_page(url, referer, extra, method, body)
            except NetworkError as exc:
                # 仅服务器故障 / 连不上时才切镜像；404、403 等属于单页问题，换镜像没有意义
                if not self._is_site_failure(exc):
                    raise
                alt = self._pick_mirror(url, tried)
                if not alt:
                    raise NetworkError(self._mirror_hint(exc)) from exc
                base, url = alt
                # 主站故障：整体切到可用镜像，后续相对地址与历史 ID 自动跟随
                self.base = base
                self._failover_note = base
                tried.add(self._host_of(base))

    @staticmethod
    def _is_site_failure(exc: Exception) -> bool:
        msg = str(exc)
        return (
            "服务器故障" in msg
            or "无法访问站点" in msg
            or "站点返回空内容" in msg
            or "timed out" in msg.lower()
        )

    def _pick_mirror(self, url: str, tried: set) -> Optional[tuple[str, str]]:
        """仅当当前请求落在镜像域名上时，才切到其它可用镜像。"""
        host = self._host_of(url)
        hosts = {self._host_of(m) for m in self._mirrors}
        if host not in hosts:
            return None
        for mirror in self._mirrors:
            mhost = self._host_of(mirror)
            if not mhost or mhost == host or mhost in tried:
                continue
            return mirror, self._retarget(url, mirror)
        return None

    def _mirror_hint(self, exc: Exception) -> str:
        msg = str(exc)
        if not self._failover_note:
            return msg
        return msg + "；已尝试镜像站点仍不可用"

    def _request_headers(self, url: str, referer: str, extra: Optional[dict],
                         body: str, verb: str, json_verbs: tuple[str, ...]) -> dict:
        """构造请求头：站点默认头 + 登录 Cookie + 规则额外头 + JSON Content-Type。"""
        headers = self._headers(referer)
        host_cookie = self._host_login_cookie(url)
        if host_cookie:
            headers["Cookie"] = host_cookie
        if extra:
            headers.update({str(k): str(v) for k, v in extra.items()})
        # 带 body 的写请求默认 JSON（规则引擎的 body 均为 JSON 字符串）
        if body and verb in json_verbs and not any(
            str(k).lower() == "content-type" for k in headers
        ):
            headers["Content-Type"] = "application/json"
        return headers

    def _fetch_url(self, url: str, referer: str = "", extra: Optional[dict] = None,
                   method: str = "", body: str = "", binary: bool = False) -> bytes | str:
        url = urllib.parse.quote(str(url), safe=":/?#[]@!$&'()*+,;=%")
        # 规则声明 impersonate 时优先走 curl_cffi（模拟 Chrome TLS 指纹，
        # 绕过 Cloudflare 等以 TLS 指纹拦截非浏览器客户端的站点），否则回退 urllib。
        impersonate = str(self.rule.get("impersonate") or "").strip().lower()
        if _HAS_CFFI and impersonate and impersonate not in ("0", "false", "no", "off"):
            return self._fetch_url_cffi(url, referer, extra, method, body, impersonate)
        raw = b""
        charset = ""
        for attempt in range(3):
            verb = method.upper() if method else ""
            headers = self._request_headers(
                url, referer, extra, body, verb, ("POST", "PUT", "PATCH")
            )
            request = urllib.request.Request(
                url,
                data=body.encode("utf-8") if body else None,
                headers=headers,
                method=verb or None,
            )
            try:
                opener = _opener_for(self.id)
                with opener.open(request, timeout=25) as resp:
                    raw = resp.read()
                    encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
                    charset = str(self.rule.get("charset") or "").strip()
                    if not charset:
                        charset = resp.headers.get_content_charset() or ""
                raw = _decompress(raw, encoding)
                if binary:
                    return raw
                break
            except urllib.error.HTTPError as exc:
                # 403/429 多为站点防爬限流，5xx 多为临时故障：短暂等待后重试；
                # 429/503 限流用更耐心的指数退避
                if exc.code in (429, 503):
                    if attempt < 3:
                        time.sleep(min(1.0 * (2 ** attempt), 6))
                        continue
                    raise NetworkError(f"站点限流 HTTP {exc.code}：{url}") from exc
                limit = 2 if exc.code in (403, 429) else (1 if exc.code >= 500 else 0)
                if attempt < limit:
                    time.sleep(0.9 * (attempt + 1))
                    continue
                if exc.code >= 500:
                    raise NetworkError(f"站点服务器故障 HTTP {exc.code}：{url}") from exc
                raise NetworkError(f"请求失败 HTTP {exc.code}：{url}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                # 网络抖动 / 并发下被掐断，退避后重试
                if attempt < 2:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                raise NetworkError(f"无法访问站点：{exc}") from exc
        if not raw:
            raise NetworkError("站点返回空内容：" + url)
        if not charset:
            match = re.search(rb"""charset=["']?([\w-]+)""", raw[:4096], re.I)
            charset = match.group(1).decode("ascii", "ignore") if match else "utf-8"
        for encoding in (charset, "utf-8", "gb18030"):
            try:
                return raw.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
        return raw.decode("utf-8", "ignore")

    def _fetch_url_cffi(self, url: str, referer: str = "", extra: Optional[dict] = None,
                        method: str = "", body: str = "", impersonate: str = "chrome") -> str:
        """用 curl_cffi 发请求（模拟 Chrome TLS 指纹），带代理与 cookie。"""
        url = urllib.parse.quote(str(url), safe=":/?#[]@!$&'()*+,;=%")
        for attempt in range(3):
            verb = (method or "GET").upper()
            headers = self._request_headers(url, referer, extra, body, verb, ("POST",))
            try:
                proxies = proxy_mod.proxy_urls_for_cffi(_proxy_for_source(self.id))
            except proxy_mod.ProxyError:
                proxies = {}
            try:
                kwargs = {
                    "headers": headers,
                    "proxies": proxies or None,
                    "timeout": 25,
                    "impersonate": impersonate,
                    "allow_redirects": True,
                }
                if verb == "POST":
                    resp = cffi_requests.post(url, data=body, **kwargs)
                else:
                    resp = cffi_requests.get(url, **kwargs)
                raw = resp.content
                charset = str(self.rule.get("charset") or "").strip() or resp.encoding or ""
            except Exception as exc:
                # 网络抖动退避后重试；连不上时给出可读错误
                if attempt < 2:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                raise NetworkError(f"无法访问站点：{exc}") from exc
            if resp.status_code in (429, 503):
                # 限流/临时过载：更长的指数退避（1s/2s/4s），比 5xx 通用重试更耐心
                if attempt < 3:
                    time.sleep(min(1.0 * (2 ** attempt), 6))
                    continue
                raise NetworkError(f"站点限流 HTTP {resp.status_code}：{url}")
            if resp.status_code >= 500:
                if attempt < 2:
                    time.sleep(0.9 * (attempt + 1))
                    continue
                raise NetworkError(f"站点服务器故障 HTTP {resp.status_code}：{url}")
            if resp.status_code in (403, 429) and attempt < 2:
                time.sleep(0.9 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise NetworkError(f"请求失败 HTTP {resp.status_code}：{url}")
            if not raw:
                raise NetworkError("站点返回空内容：" + url)
            for encoding in (charset, "utf-8", "gb18030"):
                try:
                    return raw.decode(encoding)
                except (LookupError, UnicodeDecodeError):
                    continue
            return raw.decode("utf-8", "ignore")
        raise NetworkError("无法访问站点：" + url)

    # ------------------------------------------------------------ 浏览 ----
    def search(self, query: str, filters: Optional[dict] = None) -> list[NetComic]:
        """搜索/列表；命中缓存 5 分钟内直接返回，站点故障时回退到上次成功的同名查询。"""
        key = (query or "", tuple(sorted((str(k), str(v)) for k, v in (filters or {}).items())))
        hit = self._search_cache.get(key)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        try:
            items = self._search_uncached(query, filters)
        except NetworkError:
            # 站点偶发故障（如 500）时用上次结果兜底，避免同一关键词第二次搜索直接报错
            if hit and time.time() - hit[0] < 86400:
                return hit[1]
            raise
        self._cache_put(self._search_cache, key, items)
        return items

    def categories(self, force: bool = False) -> list[dict]:
        """获取该源的动态分类列表（如 komiic 的 allCategory GraphQL 接口）。

        规则用 categoryApi 声明接口：url/method/body（内联查询）/list（结果路径）/
        id/name/count 字段路径。命中后 1 小时缓存，避免每次进入源列表页都打接口。
        """
        api = self.rule.get("categoryApi")
        if not isinstance(api, dict):
            return []
        if not force:
            hit = self._categories_cache.get(self.id)
            if hit and time.time() - hit[0] < 3600:
                return hit[1]
        method = str(api.get("method") or "POST").upper()
        body = str(api.get("body") or "")
        if method == "GET":
            body = ""
        url = str(api.get("url") or "")
        if not url:
            return []
        extra = {"Cookie": ""} if api.get("noAuth") else None
        data = json.loads(self._fetch(url, method=method, body=body, extra=extra))
        node = data
        for part in str(api.get("list") or "data.categories").split("."):
            if not part or not isinstance(node, dict):
                return []
            node = node.get(part)
        if not isinstance(node, list):
            return []
        id_path = str(api.get("id") or "id")
        name_path = str(api.get("name") or "name")
        group_path = str(api.get("group") or "")
        count_path = str(api.get("count") or "")
        out: list[dict] = []
        for item in node:
            if not isinstance(item, dict):
                continue
            cid = _pick_path(item, id_path)
            name = _pick_path(item, name_path)
            if cid in (None, "") or name in (None, ""):
                continue
            entry = {"id": str(cid), "name": str(name)}
            if group_path:
                g = _pick_path(item, group_path)
                if g not in (None, ""):
                    entry["group"] = str(g)
            if count_path:
                c = _pick_path(item, count_path)
                if c not in (None, ""):
                    try:
                        entry["count"] = int(c)
                    except (TypeError, ValueError):
                        pass
            out.append(entry)
        self._cache_put(self._categories_cache, self.id, out)
        return out

    def _search_uncached(self, query: str, filters: Optional[dict] = None) -> list[NetComic]:
        pattern = self.rule.get("listPattern")
        q = (query or "").strip()
        # JSON 接口源（如 komiic GraphQL）：searchApi 直接返回结构化列表；
        # 未配 listPattern 的纯 API 源（如 mojoin），空关键词也走 searchApi（列表即全部作品）
        api = self.rule.get("searchApi") if isinstance(self.rule.get("searchApi"), dict) else None
        if api and (q or not pattern):
            return self._search_via_api(api, q, filters)
        # 站点分类由前端本地过滤（如知音漫客）：无关键词时拉全量 JSON 按标签多选筛选
        local = self.rule.get("localList") if isinstance(self.rule.get("localList"), dict) else None
        if local and not q:
            return self._search_local(local, filters or {})
        # 路径分段筛选（如漫画人 /manhua-list-area37-tag2-group2/）：每个键可选一段，未选则省略
        seg = self.rule.get("filterSegments")
        if isinstance(seg, dict) and not q:
            url = self._abs(self._build_segment_path(seg, filters or {}))
            text = self._fetch(url)
            return self._parse_list(text, self.rule.get("filterListPattern") or pattern)
        # 搜索结果页与栏目列表页 DOM 常不一致，可单独配置 searchPattern
        if q and self.rule.get("searchPattern"):
            pattern = self.rule["searchPattern"]
        if not pattern:
            raise NetworkError("该源未配置列表规则 listPattern")
        if q:
            template = self.rule.get("searchPath") or self.rule.get("listPath")
            if not template:
                raise NetworkError("该源未配置搜索/列表地址")
            url = self._tpl(template, q=q)
            method = ""
            body = ""
            if str(self.rule.get("searchMethod") or "").upper() == "POST":
                method = "POST"
                body = self._tpl(self.rule.get("searchBody") or "{}", q=q, qRaw=query)
            text = self._fetch(url, method=method, body=body)
            return self._parse_list(text, pattern, id_prefix=str(self.rule.get("searchIdPrefix") or ""))
        # 无关键词：列表页支持站点筛选项（filterPath + filters 规则）
        path, pairs = self._build_list_url(filters or {})
        if not path:
            raise NetworkError("该源未配置搜索/列表地址")
        url = self._abs(path)
        if pairs:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(pairs)
        block_index = self._picked_block(filters or {})
        filtered = bool(pairs) or path != str(self.rule.get("listPath") or "") or block_index is not None
        list_pattern = (self.rule.get("filterListPattern") or pattern) if filtered else pattern
        text = self._fetch(url)
        # 整页包含多个分类面板（如咚漫分类页一次渲染 12 个 tab），按选项取对应面板再解析
        split = str(self.rule.get("listBlockSplit") or "")
        if split and block_index is not None:
            chunks = text.split(split)
            pos = block_index + 1
            if 0 <= pos < len(chunks):
                text = chunks[pos]
        prefix = str(self.rule.get("filterIdPrefix") or "") if filtered else ""
        return self._parse_list(text, list_pattern, id_prefix=prefix)

    def _selected_options(self, filters: dict):
        """按筛选组声明顺序产出 (key, 选中值, 匹配到的 option)，供面板截取 / 路径拼装共用。"""
        for group in (self.rule.get("filters") or []):
            if not isinstance(group, dict):
                continue
            key = str(group.get("key") or "").strip()
            wanted = str((filters or {}).get(key) or "")
            if not key or not wanted:
                continue
            for opt in (group.get("options") or []):
                if not isinstance(opt, dict):
                    continue
                value = opt.get("value") if opt.get("value") is not None else opt.get("path")
                if str(value or "") == wanted:
                    yield key, wanted, opt

    def _picked_block(self, filters: dict) -> Optional[int]:
        """返回已选项声明的面板序号（0 起），用于从整页多面板里截取对应分类。"""
        for _key, _wanted, opt in self._selected_options(filters):
            if opt.get("block") is None:
                continue
            try:
                return int(opt["block"])
            except (TypeError, ValueError):
                return None
        return None

    def _build_segment_path(self, cfg: dict, filters: dict) -> str:
        """按已选值拼装路径分段：base + 各段模板，未选（空值）的段直接省略。"""
        base = str(cfg.get("base") or self.rule.get("listPath") or "").rstrip("/")
        templates = cfg.get("templates") if isinstance(cfg.get("templates"), dict) else {}
        order = cfg.get("order") if isinstance(cfg.get("order"), list) else list(templates.keys())
        selected: dict[str, str] = {}
        for key, wanted, _opt in self._selected_options(filters):
            selected.setdefault(key, wanted)
        parts = [base]
        for key in order:
            value = selected.get(str(key))
            tpl = str(templates.get(key) or "")
            if value and tpl:
                parts.append(tpl.replace("{value}", value))
        return "".join(parts) + str(cfg.get("suffix") or "/")

    def _build_list_url(self, filters: dict) -> tuple[str, list[tuple[str, str]]]:
        """按 filters 规则拼装列表页地址：路径占位符 + 查询参数 + 整路径覆盖。"""
        groups = [g for g in (self.rule.get("filters") or []) if isinstance(g, dict)]
        path = str(self.rule.get("filterPath") or self.rule.get("listPath") or "")
        base_path = path
        combine_paths = bool(self.rule.get("combineFilterPaths"))
        pairs: list[tuple[str, str]] = []
        for group in groups:
            key = str(group.get("key") or "").strip()
            if not key:
                continue
            options = [o for o in (group.get("options") or []) if isinstance(o, dict)]
            wanted = str(filters.get(key) or "")
            chosen = None
            for opt in options:
                value = opt.get("value") if opt.get("value") is not None else opt.get("path")
                if str(value or "") == wanted:
                    chosen = opt
                    break
            token = "{" + key + "}"
            if token in path:
                pick = chosen or (options[0] if options else {})
                path = path.replace(token, str(pick.get("value") or ""))
            elif chosen and chosen.get("path"):
                option_path = str(chosen["path"])
                if combine_paths:
                    prefix = base_path.rstrip("/")
                    if option_path == prefix:
                        continue
                    segment = option_path[len(prefix):] if option_path.startswith(prefix + "/") else "/" + option_path.strip("/")
                    path = path.rstrip("/") + segment
                else:
                    path = option_path
            elif chosen and chosen.get("value"):
                pairs.append((key, str(chosen["value"])))
        return path, pairs

    def _search_local(self, cfg: dict, filters: dict) -> list[NetComic]:
        """本地多选筛选：拉取站点全量 JSON 列表，按已选标签过滤。

        站点（如知音漫客）的分类索引由前端在浏览器里本地过滤，服务端接口只接受
        单个分类 id，因此这里按同一份数据在服务端复现：同一组内任选其一即可（OR），
        不同组之间需同时满足（AND）。
        """
        url = str(cfg.get("url") or "")
        if not url:
            raise NetworkError("该源未配置本地筛选取数地址")
        data = json.loads(self._fetch(self._abs(url)))
        node = data
        for part in str(cfg.get("list") or "data").split("."):
            if not part or not isinstance(node, dict):
                break
            node = node.get(part)
        if not isinstance(node, list):
            raise NetworkError("本地筛选接口未返回列表")

        groups = [g for g in (self.rule.get("filters") or []) if isinstance(g, dict)]
        picked: list[set[str]] = []
        for group in groups:
            key = str(group.get("key") or "")
            raw = str((filters or {}).get(key) or "")
            if not key or not raw:
                continue
            options = [o for o in (group.get("options") or []) if isinstance(o, dict)]
            tags: set[str] = set()
            for token in raw.split(","):
                token = token.strip()
                if not token:
                    continue
                for opt in options:
                    value = opt.get("value") if opt.get("value") is not None else opt.get("path")
                    if str(value or "") != token:
                        continue
                    tag = str(opt.get("tag") or "").strip()
                    if not tag:
                        found = re.search(r"(\d+)", str(opt.get("path") or ""))
                        tag = found.group(1) if found else ""
                    if tag:
                        tags.add(tag)
                    break
            if tags:
                picked.append(tags)

        id_path = str(cfg.get("id") or "id")
        title_path = str(cfg.get("title") or "title")
        tag_field = str(cfg.get("tags") or "class_idlist")
        cover_tpl = str(cfg.get("cover") or "")
        latest_path = str(cfg.get("latest") or "")
        item_url = str(cfg.get("itemUrl") or "")
        match_mode = str(cfg.get("match") or "all").lower()
        tag_format = str(cfg.get("tagFormat") or "").lower()
        out: list[NetComic] = []
        for item in node:
            if not isinstance(item, dict):
                continue
            raw_tag_value = str(_pick_path(item, tag_field) or "")
            if tag_format == "pairs":
                item_tags = {p.split(",", 1)[0].strip() for p in raw_tag_value.split("|") if p.strip()}
            else:
                item_tags = set()
            if picked:
                if match_mode == "any":
                    ok = any(
                        (tag in item_tags) if tag_format == "pairs" else (("," + tag + ",") in raw_tag_value)
                        for group_tags in picked for tag in group_tags
                    )
                else:
                    ok = all(
                        any(
                            (tag in item_tags) if tag_format == "pairs" else (("," + tag + ",") in raw_tag_value)
                            for tag in group_tags
                        )
                        for group_tags in picked
                    )
                if not ok:
                    continue
            raw_id_value = _pick_path(item, id_path)
            raw_id = str(raw_id_value or "").strip()
            if not raw_id:
                continue
            comic_id = self._abs(item_url.replace("{id}", raw_id) if item_url else raw_id)
            cover = ""
            if cover_tpl:
                padded = raw_id.zfill(9) if raw_id.isdigit() else raw_id
                id3 = "/".join(padded[i:i + 3] for i in range(0, len(padded), 3))
                cover = self._abs(cover_tpl.replace("{id}", raw_id).replace("{id3}", id3))
            comic = NetComic(
                id=comic_id,
                source=self.id,
                title=_plain_text(_pick_path(item, title_path)),
                cover=_cover_url(self.id, cover) if cover else "",
                description=_plain_text(_pick_path(item, latest_path)) if latest_path else "",
            )
            self._items[comic_id] = comic
            out.append(comic)
        if not out:
            raise NetworkError("本地筛选没有匹配的漫画")
        return out

    def _parse_list(self, text: str, pattern: str = "", id_prefix: str = "") -> list[NetComic]:
        items: list[NetComic] = []
        seen: set[str] = set()
        for match in re.finditer(pattern or self.rule["listPattern"], text, re.S | re.I):
            groups = match.groupdict()
            raw_id = groups.get("id") or groups.get("href") or groups.get("url")
            raw_title = groups.get("title") or groups.get("name") or groups.get("text")
            if not raw_id or not raw_title:
                continue
            if id_prefix and not str(raw_id).startswith(id_prefix):
                raw_id = id_prefix + str(raw_id)
            list_prefix = str(self.rule.get("listIdPrefix") or "")
            if list_prefix and not str(raw_id).startswith(list_prefix):
                raw_id = list_prefix + str(raw_id)
            comic_id = self._abs(raw_id)
            if comic_id in seen:
                continue
            seen.add(comic_id)
            raw_cover = groups.get("cover") or groups.get("img") or groups.get("thumb") or ""
            cover = _cover_url(self.id, self._abs(raw_cover)) if raw_cover else ""
            comic = NetComic(
                id=comic_id,
                source=self.id,
                title=html_lib.unescape(raw_title).strip(),
                cover=cover,
                author=re.sub(r'"\s*,\s*"', ' / ', html_lib.unescape(groups.get("author") or "").strip().strip('"')),
                description=html_lib.unescape(groups.get("description") or "").strip(),
                genre=html_lib.unescape(groups.get("genre") or "").strip(),
                status=html_lib.unescape(groups.get("status") or "").strip(),
                region=html_lib.unescape(groups.get("region") or "").strip(),
                category=html_lib.unescape(groups.get("category") or groups.get("genre") or "").strip(),
                type=html_lib.unescape(groups.get("type") or "").strip(),
            )
            self._items[comic_id] = comic
            items.append(comic)
        return items

    def _search_via_api(self, api: dict, query: str, filters: Optional[dict] = None) -> list[NetComic]:
        """搜索走站点 JSON 接口（如 komiic GraphQL）：url 模板 + 列表路径 + 字段路径。

        复杂站点的搜索结果来自二进制索引或多次请求：规则可改配 steps，
        每个 emit 输出一条 JSON 记录（至少含 id/title，可选 cover/author/genre）。
        """
        steps = api.get("steps")
        if isinstance(steps, list):
            ctx = {
                "q": query,
                "base": self.base,
                "headers": {"Cookie": ""} if api.get("noAuth") else (api.get("headers") or {}),
                "referer": str(api.get("referer") or self.base),
                "filters": filters or {},
            }
            out: list[NetComic] = []
            seen: set[str] = set()
            for raw in self._pipeline().run(steps, ctx):
                try:
                    rec = json.loads(raw)
                except (TypeError, ValueError):
                    parts = str(raw or "").split("\t")
                    rec = {"id": parts[0]} if parts else {}
                    if len(parts) > 1:
                        rec["title"] = parts[1]
                    if len(parts) > 2:
                        rec["cover"] = parts[2]
                    if len(parts) > 3:
                        rec["author"] = parts[3]
                if not isinstance(rec, dict):
                    continue
                comic_id = self._abs(str(rec.get("id") or ""))
                if not comic_id or comic_id in seen:
                    continue
                seen.add(comic_id)
                cover = str(rec.get("cover") or "")
                comic = NetComic(
                    id=comic_id,
                    source=self.id,
                    title=_plain_text(rec.get("title")) or comic_id,
                    cover=_cover_url(self.id, self._abs(cover)) if cover else "",
                    author=_plain_text(rec.get("author")),
                    genre=_plain_text(rec.get("genre")),
                    status=_plain_text(rec.get("status")),
                    category=_plain_text(rec.get("genre")),
                )
                self._items[comic_id] = comic
                out.append(comic)
            if not out:
                raise NetworkError("搜索步骤未解析到漫画")
            return out
        method = str(api.get("method") or "POST").upper()
        body = str(api.get("body") or "")
        if method == "GET":
            body = ""  # GET 不带 body，避免 urllib 因非空 body 发异常请求
        # 分类筛选：源声明 categoryApi（如 komiic 的 comicByCategories）时，
        # 用 filters 里的分类键驱动 categoryBody 内联查询，把 {category} 占位符替换为分类 id。
        # 分类浏览与关键词搜索/热门列表是三种互斥的取数方式，这里优先判定分类。
        category_key = str(api.get("categoryKey") or "category")
        category_value = str((filters or {}).get(category_key) or "").strip()
        if category_value and api.get("categoryBody"):
            body = str(api["categoryBody"]).replace("{" + category_key + "}", category_value)
        elif not query and api.get("emptyBody"):
            # 空关键词：部分 GraphQL 接口（如 komiic 搜索）空串会报 Invalid keyword，
            # 规则可用 emptyBody 指定默认列表（热门/最新）查询，让打开源即可看到内容。
            body = str(api["emptyBody"])
        else:
            body = body.replace("{q}", query)
        url = str(api.get("url") or "")
        if not url:
            raise NetworkError("该源未配置 searchApi.url")
        search_extra = {"Cookie": ""} if api.get("noAuth") else None
        data = json.loads(self._fetch(url, method=method, body=body, extra=search_extra))
        node = data
        if category_value and api.get("categoryList"):
            list_path = str(api["categoryList"])
        elif not query:
            list_path = str(api.get("emptyList") or api.get("list") or "data.items")
        else:
            list_path = str(api.get("list") or "data.items")
        for part in list_path.split("."):
            if not part or not isinstance(node, dict):
                break
            node = node.get(part)
        if not isinstance(node, list):
            raise NetworkError("搜索接口未返回列表")
        id_path = str(api.get("id") or "id")
        title_path = str(api.get("title") or "title")
        cover_path = str(api.get("cover") or "imageUrl")
        author_path = str(api.get("author") or "")
        genre_path = str(api.get("genre") or "")
        status_path = str(api.get("status") or "")
        id_prefix = str(api.get("idPrefix") or "")
        url_tpl = str(api.get("itemUrl") or "{id}")

        def render(item: dict, tpl: str) -> str:
            def repl(found):
                key = found.group(1)
                value = _pick_path(item, key)
                if isinstance(value, list):
                    value = _join_names(value)
                return "" if value is None else str(value)
            return re.sub(r"\{([^{}]+)\}", repl, tpl)

        def pick(item: dict, path: str) -> str:
            value = _pick_path(item, path)
            if isinstance(value, list):
                return _join_names(value)
            if isinstance(value, bool):
                return "是" if value else "否"
            return "" if value is None else str(value)

        out: list[NetComic] = []
        seen: set[str] = set()
        for item in node:
            if not isinstance(item, dict):
                continue
            raw_id = pick(item, id_path)
            if not raw_id:
                continue
            comic_id = self._abs(id_prefix + render(item, url_tpl) if "{" in url_tpl else raw_id)
            if comic_id in seen:
                continue
            seen.add(comic_id)
            cover = pick(item, cover_path)
            comic = NetComic(
                id=comic_id,
                source=self.id,
                title=_plain_text(pick(item, title_path)),
                cover=_cover_url(self.id, self._abs(cover)) if cover else "",
                author=_plain_text(pick(item, author_path)),
                genre=_plain_text(pick(item, genre_path)),
                status=_plain_text(pick(item, status_path)),
                category=_plain_text(pick(item, genre_path)),
            )
            self._items[comic_id] = comic
            out.append(comic)
        if not out:
            raise NetworkError("搜索接口未解析到漫画")
        return out

    def detail(self, comic_id: str, force: bool = False) -> NetComic:
        key = self._abs(comic_id)
        hit = self._detail_cache.get(key)
        if hit and not force and time.time() - hit[0] < INFO_MEM_TTL:
            return hit[1]
        if not force:
            stored = self._load_info("detail", key)
            if isinstance(stored, dict) and stored.get("title"):
                try:
                    comic = NetComic(**stored)
                except TypeError:
                    comic = None
                if comic is not None:
                    self._cache_put(self._detail_cache, key, comic)
                    return comic
        comic = self._detail_uncached(comic_id)
        self._cache_put(self._detail_cache, key, comic)
        self._save_info("detail", key, asdict(comic))
        return comic

    # ------------------------------------------------- 详情/章节磁盘缓存 ----
    def _info_path(self, kind: str, key: str) -> str:
        # 缓存键带规则版本：规则修正字段解析后递增 version，旧详情 / 章节缓存自动失效
        version = str(self.rule.get("version") or "")
        digest = hashlib.sha1((version + "\n" + key).encode("utf-8")).hexdigest()[:20]
        return os.path.join(config.CACHE_DIR, "net", self.id, "%s-%s.json" % (kind, digest))

    def _load_info(self, kind: str, key: str):
        if INFO_CACHE_TTL <= 0:
            return None
        path = self._info_path(kind, key)
        try:
            if time.time() - os.path.getmtime(path) > INFO_CACHE_TTL:
                return None
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("key") != key:
            return None
        return payload.get("data")

    def _save_info(self, kind: str, key: str, data) -> None:
        if INFO_CACHE_TTL <= 0:
            return
        path = self._info_path(kind, key)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"key": key, "at": time.time(), "data": data}, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            pass

    def _detail_uncached(self, comic_id: str) -> NetComic:
        url = self._abs(comic_id)
        cached = self._items.get(url)
        detail_api = self.rule.get("detailApi")
        if isinstance(detail_api, dict):
            return self._detail_via_api(detail_api, url, cached)
        pattern = self.rule.get("detailPattern")
        field_keys = ("title", "cover", "author", "description", "status", "genre", "region", "category", "type", "updated", "published")
        field_patterns = {key: self.rule.get(key + "Pattern") for key in field_keys}
        field_patterns = {key: val for key, val in field_patterns.items() if val}
        if not pattern and not field_patterns:
            if cached:
                return cached
            name = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1]) or "未命名"
            return NetComic(id=url, source=self.id, title=name)
        # 站点详情页本身不含元数据时，规则可指定另一个页面做字段解析（id 仍是原 URL）
        detail_url = str(self.rule.get("detailUrl") or "")
        if detail_url:
            slug = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
            gid_match = re.search(r"(\d+)", slug)
            detail_url = (detail_url.replace("{slug}", slug)
                          .replace("{id}", gid_match.group(1) if gid_match else slug)
                          .replace("{base}", self.base))
        else:
            detail_url = url
        text = self._fetch(detail_url)
        groups: dict = {}
        if pattern:
            match = re.search(pattern, text, re.S | re.I)
            if match:
                groups = {k: v for k, v in match.groupdict().items() if v}
        # 独立字段规则优先于 detailPattern 中的同名分组，便于按站点分块编写
        for key, fp in field_patterns.items():
            if key == "genre":
                # 分类常是页面上多个标签（每个分类一个 <a>），收集全部而不是只取第一个
                values = []
                for found in re.finditer(fp, text, re.S | re.I):
                    value = found.groupdict().get(key)
                    if value is None and found.groups():
                        value = found.group(1)
                    if value:
                        values.append(value)
                if values:
                    groups[key] = ",".join(values)
                continue
            found = re.search(fp, text, re.S | re.I)
            if not found:
                continue
            value = found.groupdict().get(key)
            if value is None and found.groups():
                value = found.group(1)
            if value:
                groups[key] = value
        # 独立字段的 genre 常是多个 <a>标签</a> 拼在一起（如动漫星空 / 顶漫画）；
        # 逐个剥掉内层标签（可能再包一层 <span>）后用逗号连接，供前端拆成多个分类标签。
        if groups.get("genre") and "<" in groups["genre"]:
            parts = [
                html_lib.unescape(re.sub(r"<[^>]+>", "", t)).strip()
                for t in re.findall(r"<a[^>]*>([\s\S]*?)</a>", groups["genre"], re.I)
            ]
            if not parts:
                parts = [html_lib.unescape(re.sub(r"<[^>]+>", "", groups["genre"])).strip()]
            groups["genre"] = ",".join(dict.fromkeys(p for p in parts if p))
        # 站点用空格分隔同一行多个分类（如 <span class="tag">热血 玄幻 战斗</span>）
        sep = str(self.rule.get("genreSeparator") or "")
        if sep and groups.get("genre"):
            tokens = [t.strip() for t in re.split(sep, groups["genre"]) if t.strip()]
            groups["genre"] = ",".join(dict.fromkeys(tokens))
        # 统一清理分类之间的空白与重复项
        if groups.get("genre"):
            tokens = [t.strip() for t in groups["genre"].split(",") if t.strip()]
            groups["genre"] = ",".join(dict.fromkeys(tokens))
        # 规则未提供简介（或未匹配到）时，退回页面 meta 描述，避免详情页简介为空
        if not groups.get("description"):
            for pat in (
                r'<meta[^>]+(?:property|name)=["\']og:description["\'][^>]+content=["\'](?P<d>[^"\']*)',
                r'<meta[^>]+(?:property|name)=["\']description["\'][^>]+content=["\'](?P<d>[^"\']*)',
                r'<meta[^>]+content=["\'](?P<d>[^"\']*)["\'][^>]+(?:property|name)=["\'](?:og:)?description',
            ):
                found = re.search(pat, text, re.S | re.I)
                if found and found.group("d").strip():
                    groups["description"] = html_lib.unescape(found.group("d")).strip()
                    break
        if groups.get("description") and "<" in groups["description"]:
            groups["description"] = html_lib.unescape(re.sub(r"<[^>]+>", "", groups["description"])).strip()
        if not groups.get("title"):
            site_hit = re.search(r'<meta[^>]+(?:property|name)=["\']og:site_name["\'][^>]+content=["\']([^"\']+)', text, re.S | re.I)
            site_name = html_lib.unescape(site_hit.group(1)).strip() if site_hit else ""
            for pat in (
                r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\'](?P<t>[^"\']+)',
                r'<meta[^>]+content=["\'](?P<t>[^"\']+)["\'][^>]+(?:property|name)=["\']og:title',
                r'<meta[^>]+(?:property|name)=["\']twitter:title["\'][^>]+content=["\'](?P<t>[^"\']+)',
                r"<title[^>]*>(?P<t>[^<]+)</title>",
            ):
                found = re.search(pat, text, re.S | re.I)
                if not found:
                    continue
                raw = html_lib.unescape(found.group("t")).strip()
                for sep in (" - ", " | ", " – "):
                    if sep in raw:
                        raw = raw.split(sep)[0].strip()
                if site_name and raw.endswith(site_name):
                    raw = raw[: -len(site_name)].rstrip(" -|–_").strip()
                if raw:
                    groups["title"] = raw
                    break
        if not groups.get("cover"):
            for pat in (
                r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\'](?P<c>[^"\']+)',
                r'<meta[^>]+content=["\'](?P<c>[^"\']+)["\'][^>]+(?:property|name)=["\']og:image',
            ):
                found = re.search(pat, text, re.S | re.I)
                if found:
                    groups["cover"] = found.group("c")
                    break
        if not groups and not cached:
            raise NetworkError("详情页解析失败，请检查 detailPattern")
        # JSON 接口源的布尔/枚举字段映射成中文展示值，如 {"true": "已完结", "false": "连载中"}
        status_map = self.rule.get("statusMap")
        if isinstance(status_map, dict) and groups.get("status") is not None:
            key = str(groups.get("status")).strip().lower()
            mapped = status_map.get(key)
            if mapped:
                groups["status"] = mapped
        title = html_lib.unescape(groups.get("title") or (cached.title if cached else "未命名")).strip()
        if groups.get("cover"):
            cover = _cover_url(self.id, self._abs(groups["cover"]))
        else:
            cover = cached.cover if cached else ""
        return NetComic(
            id=url,
            source=self.id,
            title=title,
            cover=cover,
            author=html_lib.unescape(groups.get("author") or (cached.author if cached else "")).strip(),
            description=html_lib.unescape(groups.get("description") or (cached.description if cached else "")).strip(),
            genre=html_lib.unescape(groups.get("genre") or (cached.genre if cached else "")).strip(),
            status=html_lib.unescape(groups.get("status") or (cached.status if cached else "")).strip(),
            region=html_lib.unescape(groups.get("region") or (cached.region if cached else "")).strip(),
            category=html_lib.unescape(groups.get("category") or groups.get("genre") or (cached.category if cached else "")).strip(),
            type=html_lib.unescape(groups.get("type") or (cached.type if cached else "")).strip(),
            updated=html_lib.unescape(groups.get("updated") or (cached.updated if cached else "")).strip(),
            published=html_lib.unescape(groups.get("published") or (cached.published if cached else "")).strip(),
        )

    def _detail_via_api(self, api: dict, url: str, cached: Optional[NetComic]) -> NetComic:
        """详情走站点 JSON 接口（如快看 mini API），与章节共用同一次请求。"""
        slug = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
        groups = {"slug": slug, "id": url, "base": self.base}
        match = re.search(str(api.get("match") or ""), url, re.S | re.I) if api.get("match") else None
        if match:
            groups.update({k: v for k, v in match.groupdict().items() if v})
        template = str(api.get("url") or "")
        for key, value in groups.items():
            template = template.replace("{" + key + "}", str(value))
        template = template.replace("{base}", self.base)
        if not template:
            raise NetworkError("该源未配置 detailApi.url")
        # JSON 接口源（如 komiic GraphQL）支持 POST + body 模板（{key} 用 match 分组填充）
        method = str(api.get("method") or "").upper()
        body = ""
        if api.get("body"):
            body = str(api["body"])
            for key, value in groups.items():
                body = body.replace("{" + key + "}", str(value))
            body = body.replace("{base}", self.base)
        raw = self._fetch(template, referer=url, method=method, body=body)
        data = _api_json(raw, api)
        node = data
        for part in str(api.get("list") or "").split("."):
            if not part:
                continue
            node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            raise NetworkError("详情接口返回结构异常")
        fields = api.get("fields") if isinstance(api.get("fields"), dict) else {}

        def read(name: str) -> str:
            path = str(fields.get(name) or name)
            as_date = path.endswith("|date")
            if as_date:
                path = path[: -len("|date")]
            strip_html = path.endswith("|text")
            if strip_html:
                path = path[: -len("|text")]
            value = _pick_path(node, path)
            if as_date:
                # 站点常返回毫秒时间戳，转成 2026-11-26 这样的短日期
                try:
                    stamp = float(value)
                except (TypeError, ValueError):
                    return ""
                if stamp > 1e11:
                    stamp /= 1000.0
                return time.strftime("%Y-%m-%d", time.localtime(stamp))
            if isinstance(value, list):
                # 对象数组（如 komiic authors:[{name}] / categories:[{name}]）提取 name 字段拼接
                names = []
                for item in value:
                    if isinstance(item, dict):
                        names.append(str(item.get("name") or item.get("title") or ""))
                    elif item not in (None, ""):
                        names.append(str(item))
                value = "、".join(n for n in names if n)
            if isinstance(value, bool):
                value = "是" if value else "否"
            text = _unescape_text("" if value is None else str(value)).strip()
            if strip_html:
                # 富文本简介：去掉 HTML 标签，仅保留纯文本
                text = re.sub(r"<[^>]+>", "", text)
                text = html_lib.unescape(text).strip()
            return text

        title = read("title") or (cached.title if cached else "未命名")
        cover = read("cover")
        status = read("status")
        # JSON 接口源的布尔/枚举字段映射成中文展示值（如 {"ongoing": "连载中"}）
        status_map = self.rule.get("statusMap")
        if isinstance(status_map, dict) and status:
            mapped = status_map.get(str(status).strip().lower())
            if mapped:
                status = mapped
        return NetComic(
            id=url,
            source=self.id,
            title=title,
            cover=_cover_url(self.id, self._abs(cover)) if cover else (cached.cover if cached else ""),
            author=read("author"),
            description=read("description"),
            genre=read("genre"),
            status=status,
            region=read("region"),
            category=read("category") or read("genre"),
            type=read("type"),
            updated=read("updated"),
            published=read("published"),
        )

    def chapters(self, comic_id: str, force: bool = False) -> list[NetChapter]:
        key = self._abs(comic_id)
        hit = self._chapters_cache.get(key)
        if hit and not force and time.time() - hit[0] < INFO_MEM_TTL:
            return hit[1]
        if not force:
            stored = self._load_info("chapters", key)
            if isinstance(stored, list):
                try:
                    items = [NetChapter(**row) for row in stored if isinstance(row, dict)]
                except TypeError:
                    items = []
                if items:
                    self._cache_put(self._chapters_cache, key, items)
                    return items
        try:
            items = self._chapters_uncached(comic_id)
        except NetworkError:
            # 章节取不到时不让整部作品报错：详情页照常显示封面/信息，章节数为 0
            items = []
        if self.rule.get("singleChapter") and len(items) > 1:
            # Hitomi 这类「一个画廊 = 一本单行本」的站点：图片文件不是章节，
            # 统一折叠成一个「全一册」章节，图片仍由 pageApi 展开。
            first = items[0]
            items = [NetChapter(
                id=first.id, comic_id=first.comic_id,
                name=str(self.rule.get("singleChapterName") or "全一册"),
                number="", order=0, page_count=0, access="",
            )]
        if items:
            # 空目录不落缓存：规则修正后下一次请求即可重新解析，不必等缓存过期
            self._cache_put(self._chapters_cache, key, items)
            self._save_info("chapters", key, [asdict(c) for c in items])
        return items

    def _chapters_uncached(self, comic_id: str) -> list[NetChapter]:
        api = self.rule.get("chaptersApi")
        if isinstance(api, dict):
            if isinstance(api.get("steps"), list):
                items = self._chapters_via_steps(api, comic_id)
                if items:
                    return self._reorder_chapters(items)
            else:
                return self._reorder_chapters(self._chapters_via_api(api, comic_id))
        pattern = self.rule.get("chapterPattern")
        if not pattern:
            return []
        url = self._abs(comic_id)
        template = self.rule.get("chaptersPath") or "{id}"
        comic_slug = url.rstrip("/").rsplit("/", 1)[-1]
        # comicSlug 用于 API 型源：站点地址与接口地址不同域时，章节接口仍能拿到数字 ID
        text = self._fetch(self._tpl(template, id=url, base=self.base, comicSlug=comic_slug), referer=url)
        chapter_tpl = str(self.rule.get("chapterPath") or "")
        block = self.rule.get("chapterBlock")
        if block:
            found = re.search(block, text, re.S | re.I)
            if found:
                text = found.group(0)
        out: list[NetChapter] = []
        seen: set[str] = set()
        paid_pat = self.rule.get("paidPattern")
        free_pat = self.rule.get("freePattern")
        try:
            window = int(self.rule.get("accessWindow") or 240)
        except (TypeError, ValueError):
            window = 240
        window = max(20, window)
        matches = list(re.finditer(pattern, text, re.S | re.I))
        for index, match in enumerate(matches):
            groups = match.groupdict()
            raw_id = groups.get("id") or groups.get("href") or groups.get("url")
            raw_name = groups.get("name") or groups.get("title") or groups.get("alt")
            if not raw_id or not raw_name:
                continue
            if chapter_tpl:
                raw_id = (
                    chapter_tpl.replace("{id}", str(raw_id))
                    .replace("{comicId}", comic_slug)
                    .replace("{base}", self.base)
                )
            chapter_id = self._abs(raw_id)
            if chapter_id in seen:
                continue
            seen.add(chapter_id)
            # 章节收费/免费标记通常紧跟在链接之后（金币锁 / 免 / app 角标）。
            # 匹配窗口截止到下一章节起点，避免误用下一章的角标。
            tail_end = match.end() + window
            if index + 1 < len(matches):
                tail_end = min(tail_end, matches[index + 1].start())
            tail = text[match.end(): tail_end]
            access = ""
            if paid_pat and re.search(paid_pat, tail, re.S | re.I):
                access = "paid"
            elif free_pat and re.search(free_pat, tail, re.S | re.I):
                access = "free"
            out.append(
                NetChapter(
                    id=chapter_id,
                    comic_id=url,
                    name=_unescape_text(raw_name).strip(),
                    number=html_lib.unescape(groups.get("number") or "").strip(),
                    order=index,
                    page_count=0,
                    access=access,
                )
            )
        if not out:
            # 单本作品（详情页没有章节列表）用「开始阅读」按钮兜底成一个章节
            fallback = self.rule.get("chapterFallback")
            if isinstance(fallback, dict) and fallback.get("pattern"):
                found = re.search(str(fallback["pattern"]), text, re.S | re.I)
                href = (found.groupdict().get("id") or found.groupdict().get("href")) if found else None
                if href:
                    return [NetChapter(
                        id=self._abs(href),
                        comic_id=url,
                        name=str(fallback.get("name") or "全一册"),
                        order=0,
                    )]
            # 站点没有可解析的章节时返回空目录，由界面显示「0 话」，
            # 不再当成解析失败弹错误；规则修好后点刷新即可重新获取。
            return []
        return self._reorder_chapters(out)

    @staticmethod
    def _chapter_number(name: str) -> Optional[float]:
        found = re.search(r"\d+(?:\.\d+)?", name or "")
        return float(found.group(0)) if found else None

    def _sort_by_number(self, out: list[NetChapter]) -> list[NetChapter]:
        """按标题里的编号排序（第12话 / 第100回 / 12.5）。

        无编号条目（大结局、番外、公告）取最近的已编号条目的编号：先向前找，
        找不到再用后一个，避免目录首尾的无编号条目被排到最前面。
        """
        numbers = [self._chapter_number(c.name) for c in out]
        keys: list[Optional[float]] = [None] * len(out)
        prev: Optional[float] = None
        for index, number in enumerate(numbers):
            if number is not None:
                prev = number
            keys[index] = prev
        nxt: Optional[float] = None
        for index in range(len(out) - 1, -1, -1):
            if numbers[index] is not None:
                nxt = numbers[index]
            if keys[index] is None:
                keys[index] = nxt if nxt is not None else 0.0
        order = sorted(range(len(out)), key=lambda i: (keys[i], i))
        return [out[i] for i in order]

    def _reorder_chapters(self, out: list[NetChapter]) -> list[NetChapter]:
        """按规则调整目录顺序：number 按标题编号，chapterReverse 整体反转。"""
        sort_mode = str(self.rule.get("chapterSort") or "").strip().lower()
        if sort_mode == "number":
            out = self._sort_by_number(out)
        elif self.rule.get("chapterReverse"):
            # 部分站点（如漫本）目录按最新在前排列，反转后默认升序即从第一话开始
            out = list(reversed(out))
        else:
            return out
        for index, chapter in enumerate(out):
            chapter.order = index
        return out

    def _chapters_via_steps(self, api: dict, comic_id: str) -> list[NetChapter]:
        """章节列表用 steps 管道解析（如动漫星空的 JSONP 目录接口）。"""
        url = self._abs(comic_id)
        slug = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
        match_pat = str(api.get("match") or "")
        if match_pat and not re.search(match_pat, url, re.S | re.I):
            return []
        ctx = {
            "comic": url,
            "id": url,
            "slug": slug,
            "comicId": slug,
            "base": self.base,
            "headers": api.get("headers") or {},
            "referer": url,
        }
        out: list[NetChapter] = []
        seen: set[str] = set()
        for raw in self._pipeline().run(api["steps"], ctx):
            parts = str(raw or "").split("\t")
            if len(parts) < 2:
                continue
            cid, name = parts[0].strip(), parts[1].strip()
            if not cid or not name:
                continue
            chapter_id = self._abs(cid)
            if chapter_id in seen:
                continue
            seen.add(chapter_id)
            try:
                pages = int(parts[2]) if len(parts) > 2 and str(parts[2]).strip() else 0
            except ValueError:
                pages = 0
            out.append(NetChapter(
                id=chapter_id, comic_id=url, name=html_lib.unescape(name),
                number="", order=len(out), page_count=pages, access="",
            ))
        return out

    def _chapters_via_api(self, api: dict, comic_id: str) -> list[NetChapter]:
        """章节列表走站点 JSON 接口（如包子漫画系列）。"""
        url = self._abs(comic_id)
        slug = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
        groups: dict[str, str] = {"slug": slug, "id": url, "base": self.base}
        match_pat = str(api.get("match") or "")
        found = re.search(match_pat, url, re.S | re.I) if match_pat else None
        # match 参数（如包子漫画的 mid）是漫画的固定 ID，持久化缓存后可跳过详情页下载，
        # 直接请求目录 API，把二次进入的「详情页 6s+」省掉。
        matched = False
        if match_pat and not found:
            cached_params = self._load_info("match", url)
            if isinstance(cached_params, dict):
                groups.update({k: str(v) for k, v in cached_params.items() if v})
                matched = True
                found = True
            else:
                match_url = str(api.get("matchUrl") or "").replace("{slug}", slug).replace("{id}", url)
                candidates: list[str] = []
                if match_url:
                    candidates.append(match_url)
                fallback = str(api.get("matchFallbackUrl") or "")
                if fallback:
                    fallback = fallback.replace("{slug}", slug).replace("{id}", url).replace("{base}", self.base)
                    if fallback not in candidates:
                        candidates.append(fallback)
                errors: list[Exception] = []
                for candidate in candidates:
                    try:
                        text = self._fetch(candidate, referer=url)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(exc)
                        continue
                    found = re.search(match_pat, text, re.S | re.I)
                    if found:
                        break
                if not found:
                    if errors and len(errors) == len(candidates):
                        # 页面本身没拿到，重试两次仍失败，提示重试而不是规则错误
                        raise NetworkError(f"章节页面请求失败，请稍后重试：{errors[0]}")
                    raise NetworkError("章节接口参数解析失败，请检查 chaptersApi.match")
        if found:
            params = {k: v for k, v in (found.groupdict() if hasattr(found, "groupdict") else {}).items() if v}
            groups.update(params)
            if match_pat and not matched and params:
                self._save_info("match", url, params)
        template = str(api.get("url") or "").replace("{slug}", slug).replace("{base}", self.base)
        for key, value in groups.items():
            template = template.replace("{" + key + "}", str(value))
        # 少数站点的目录接口只接受 POST（如漫画库 /comic/{id}），method/body 可配
        method = str(api.get("method") or "").upper()
        body = ""
        if api.get("body"):
            body = str(api.get("body"))
            for key, value in groups.items():
                body = body.replace("{" + key + "}", str(value))
            body = body.replace("{slug}", slug).replace("{base}", self.base)
        raw = self._fetch(template, referer=url, method=method, body=body)
        data = _api_json(raw, api)
        node = data
        for part in str(api.get("list") or "data.chapters").split("."):
            if not isinstance(node, dict):
                raise NetworkError("章节接口返回结构异常")
            node = node.get(part)
        if not isinstance(node, list):
            raise NetworkError("章节接口未返回章节")
        name_path = str(api.get("name") or "attributes.title")
        name_tpl = str(api.get("nameTemplate") or "")
        order_path = str(api.get("order") or "attributes.order")
        number_path = str(api.get("number") or "attributes.number")
        pages_path = str(api.get("pageCount") or "")
        access_path = str(api.get("access") or "")
        access_map = api.get("accessMap") if isinstance(api.get("accessMap"), dict) else {}
        url_tpl = str(api.get("chapterUrl") or "{base}/chapter/{id}")

        def render(item: dict) -> str:
            def repl(found):
                key = found.group(1)
                value = _pick_path(item, key)
                if value is None:
                    value = groups.get(key)
                return "" if value is None else str(value)
            return re.sub(r"\{([^{}]+)\}", repl, url_tpl)

        out: list[NetChapter] = []
        seen: set[str] = set()
        for index, item in enumerate(node):
            if not isinstance(item, dict):
                continue
            chapter_id = self._abs(render(item))
            if not chapter_id or chapter_id in seen:
                continue
            seen.add(chapter_id)
            name = str(_pick_path(item, name_path) or "").strip() or ("第 %d 话" % (index + 1))
            if name_tpl:
                # 用模板拼章节名（如 komiic 的「第 {serial} 话」），占位符取 item 字段
                def _name_repl(found):
                    key = found.group(1)
                    value = _pick_path(item, key)
                    return "" if value is None else str(value)
                rendered = re.sub(r"\{([^{}]+)\}", _name_repl, name_tpl)
                if rendered.strip():
                    name = rendered
            try:
                order = int(_pick_path(item, order_path))
            except (TypeError, ValueError):
                order = index
            name = html_lib.unescape(name)
            number = str(_pick_path(item, number_path) or "").strip()
            if number and not re.fullmatch(r"\d+(?:\.\d+)?", number):
                # 有的源把 slug（如 6-185079-4）填成 number，改成从标题提取序号
                hit = re.search(r"第\s*(\d+(?:\.\d+)?)\s*[话話集章回节節卷]", name)
                number = hit.group(1) if hit else ""
            access = ""
            if access_path and access_map:
                flag = _pick_path(item, access_path)
                access = str(access_map.get(str(flag).strip().lower(), "") or "")
            page_count = 0
            if pages_path:
                try:
                    page_count = int(_pick_path(item, pages_path) or 0)
                except (TypeError, ValueError):
                    page_count = 0
            out.append(
                NetChapter(
                    id=chapter_id,
                    comic_id=url,
                    name=name,
                    number=number,
                    order=order,
                    page_count=page_count,
                    access=access,
                )
            )
        if not out and self.rule.get("chapterFallbackSelf"):
            # 单篇/单话型站点（如动漫星空的部分条目）没有章节目录，
            # 直接把当前详情页当作唯一章节，避免整源报「未解析到章节」。
            comic = self._items.get(url)
            name = (comic.title if comic else "") or urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1])
            out.append(NetChapter(id=url, comic_id=url, name=name, number="",
                                  order=0, page_count=0, access=""))
        return out

    # ------------------------------------------------------------ 页面 ----
    def pages(self, comic_id: str, chapter_id: str) -> list[str]:
        blocked = str(self.rule.get("readBlocked") or "").strip()
        if blocked:
            raise NetworkError(blocked)
        chapter_url = self._abs(chapter_id)
        # 部分站点（如看漫画）的图片地址带短时效 auth_key，缓存时间必须短于签名有效期，
        # 否则会反复复用已过期地址导致整章图片获取失败。规则可用 pageListTTL 覆盖。
        try:
            list_ttl = int(self.rule.get("pageListTTL") or PAGE_LIST_TTL)
        except (TypeError, ValueError):
            list_ttl = PAGE_LIST_TTL
        list_ttl = max(0, list_ttl)
        cache_ttl = min(PAGES_CACHE_TTL, list_ttl) if list_ttl else 0
        hit = self._pages_cache.get(chapter_url)
        if hit and time.time() - hit[0] < cache_ttl:
            return hit[1]
        # 阅读器会并发请求同一章的多张图：加锁避免同一章节被重复解析 N 次，
        # 同时先查一次磁盘缓存，进程重启后也能秒开。
        with _page_lock(self.id, chapter_url):
            hit = self._pages_cache.get(chapter_url)
            if hit and time.time() - hit[0] < cache_ttl:
                return hit[1]
            saved = _page_list_read(self.id, chapter_url, str(self.rule.get("version") or ""), list_ttl)
            if saved:
                self._pages_cache[chapter_url] = (time.time(), saved)
                return saved
            urls = self._pages_uncached(comic_id, chapter_id, chapter_url)
            self._pages_cache[chapter_url] = (time.time(), urls)
            _page_list_write(self.id, chapter_url, urls, str(self.rule.get("version") or ""))
            return urls

    def _pages_uncached(self, comic_id: str, chapter_id: str, chapter_url: str) -> list[str]:
        api = self.rule.get("pageApi")
        if isinstance(api, dict):
            try:
                api_urls = self._pages_via_api(api, chapter_url, comic_id)
            except NetworkError:
                # GraphQL 接口返回明确的业务错误（如配额耗尽、需要登录）时，
                # 不再静默回退成「未找到图片」，直接把真实原因抛给用户。
                if api.get("errorFrom"):
                    raise
                api_urls = []
            except Exception:  # noqa: BLE001  接口技术异常时回退到 HTML 解析
                api_urls = []
            if api_urls:
                min_pages = int(api.get("minPages") or 0)
                if len(api_urls) >= min_pages:
                    self._pages_cache[chapter_url] = (time.time(), api_urls)
                    _page_list_write(self.id, chapter_url, api_urls, str(self.rule.get("version") or ""))
                return api_urls
            if api.get("strict") and api.get("error"):
                raise NetworkError(str(api["error"]))
        template = self.rule.get("pagesPath") or "{chapter}"
        text = self._fetch(
            self._tpl(template, chapter=chapter_url, id=self._abs(comic_id), base=self.base),
            referer=self._abs(comic_id),
        )
        if str(self.rule.get("imageDecode") or "") == "rumanhua":
            decoded = _rumanhua_pages(text)
            if decoded:
                return decoded
            raise NetworkError("未解析到如漫画正文图片，请稍后重试")
        urls: list[str] = []
        seen: set[str] = set()
        pattern = self.rule.get("pagePattern")
        page_steps = self.rule.get("pageSteps")
        if page_steps:
            # 页面图片也由 JSON steps 解码：先把正则命中写入上下文，再由算子处理
            runner = self._pipeline()
            if pattern:
                for match in re.finditer(pattern, text, re.S | re.I):
                    groups = {k: v for k, v in match.groupdict().items() if v is not None}
                    if not groups and match.groups():
                        groups["src"] = match.group(1)
                    ctx = dict(groups)
                    ctx.update({
                        "chapter": chapter_url, "comic": self._abs(comic_id),
                        "base": self.base, "text": text,
                    })
                    runner.run(page_steps, ctx, urls, seen)
            else:
                runner.run(page_steps, {
                    "chapter": chapter_url, "comic": self._abs(comic_id),
                    "base": self.base, "text": text,
                }, urls, seen)
        elif pattern:
            for match in re.finditer(pattern, text, re.S | re.I):
                groups = match.groupdict()
                raw = groups.get("src") or groups.get("url") or groups.get("img")
                if not raw and match.groups():
                    raw = match.group(1)
                self._push_page(urls, seen, raw)
        if not urls and not self.rule.get("pagePatternStrict"):
            for match in IMG_FALLBACK.finditer(text):
                self._push_page(urls, seen, match.group(1))
        if not urls:
            if self.rule.get("pagePatternStrict"):
                raise NetworkError("该源在线阅读暂不可用：章节图片接口受限")
            raise NetworkError("未在阅读页中找到图片，请检查 pagePattern")
        return urls

    def _series_mid(self, api: dict, comic_id: str) -> str:
        """部分站点的章节 URL 不含作品 mid，需要从章节列表页读取（如 data-mid）。"""
        tpl = str(api.get("midUrl") or "").strip()
        if not tpl:
            return ""
        hit = self._mid_cache.get(comic_id)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        slug = comic_id.rstrip("/").split("/")[-1]
        mid = ""
        candidates = [tpl]
        fallback = str(api.get("midFallbackUrl") or "")
        if fallback:
            fallback = fallback.replace("{base}", self.base)
            if fallback not in candidates:
                candidates.append(fallback)
        pattern = str(api.get("midPattern") or r'data-mid="(\d+)"')
        failed = 0
        for candidate in candidates:
            target = candidate.replace("{slug}", slug).replace("{base}", self.base)
            try:
                text = self._fetch(target, referer=comic_id)
            except Exception:  # noqa: BLE001
                failed += 1
                continue
            found = re.search(pattern, text)
            if found:
                mid = found.group(1)
                break
        if not mid and failed == len(candidates):
            # 全都没抓到页面（网络抖动）时不缓存空结果，下次重新尝试
            return ""
        self._mid_cache[comic_id] = (time.time(), mid)
        return mid

    def _pipeline(self) -> Pipeline:
        """构造通用 JSON 流水线执行器：HTTP 能力由本源提供，算子与站点无关。"""
        def fetch(path: str, referer: str = "", extra: Optional[dict] = None,
                  method: str = "", body: str = "", binary: bool = False) -> bytes | str:
            return self._fetch(path, referer=referer, extra=extra, method=method,
                               body=body, binary=binary)
        return Pipeline(fetch, self.base, self._abs, self._push_page)

    def _pages_via_api(self, api: dict, chapter_url: str, comic_id: str) -> list[str]:
        """章节图片接口：简单接口走通用 JSON 路径提取，复杂接口由 JSON steps 编排。"""
        match_pat = api.get("match") or r"/id/(?P<id>\d+)/cid/(?P<cid>\d+)"
        found = re.search(match_pat, chapter_url)
        if not found:
            return []
        ctx = {k: v for k, v in found.groupdict().items() if v is not None}
        ctx.update({
            "chapter": chapter_url,
            "comic": self._abs(comic_id),
            "base": self.base,
            "headers": api.get("headers") or {},
            "referer": str(api.get("referer") or "").replace("{chapter}", chapter_url),
        })
        for key, value in api.items():
            if key in ("steps", "match", "headers"):
                continue
            if isinstance(value, (str, int, float, bool)):
                ctx.setdefault(key, value)
        if api.get("midUrl"):
            ctx["mid"] = self._series_mid(api, comic_id) or ""
        url = str(api.get("url") or chapter_url)
        for key, value in ctx.items():
            if key in ("comic", "base", "headers", "referer", "chapter"):
                continue
            url = url.replace("{" + key + "}", str(value))
        url = url.replace("{chapter}", chapter_url).replace("{base}", self.base)
        ctx["apiUrl"] = url
        steps = api.get("steps")
        if steps:
            result = self._pipeline().run(steps, ctx)
            if not result:
                # 接口返回 GraphQL errors（如配额耗尽、需要登录）时给出明确原因，
                # 而不是回退成「未在阅读页中找到图片」这种误导性错误。
                err = self._api_error_text(ctx, api)
                if err:
                    raise NetworkError(err)
            return result
        text = self._fetch(url, referer=str(ctx["referer"]), extra=api.get("headers"))
        data = json.loads(text)
        node = data
        for part in str(api.get("list") or "picture").split("."):
            if not isinstance(node, dict):
                return []
            node = node.get(part)
        if not isinstance(node, list):
            return []
        field = str(api.get("field") or "url")
        urls: list[str] = []
        seen: set[str] = set()
        for item in node:
            raw = item.get(field) if isinstance(item, dict) else item
            self._push_page(urls, seen, raw if isinstance(raw, str) else None)
        return urls

    def _api_error_text(self, ctx: dict, api: dict) -> str:
        """从 GraphQL 响应上下文中提取错误信息，用于明确报错而非静默回退。

        errorFrom 指定 ctx 中存放 JSON 响应（已 json 解析）的变量名（如 ``d``）。
        命中 errors 数组时，取第一个 error 的 message（优先），并附上 code。
        """
        var = str(api.get("errorFrom") or "d")
        data = ctx.get(var)
        if not isinstance(data, dict):
            return ""
        errors = data.get("errors")
        if not isinstance(errors, list) or not errors:
            return ""
        first = errors[0] if isinstance(errors[0], dict) else {}
        message = str(first.get("message") or "").strip()
        if not message:
            return ""
        ext = first.get("extensions")
        code = str(ext.get("code") or "").strip() if isinstance(ext, dict) else ""
        if code:
            message = message + "（" + code + "）"
        hint = str(api.get("errorHint") or "").strip()
        if hint:
            message = message + "；" + hint
        return message

    def _push_page(self, urls: list[str], seen: set[str], raw: Optional[str]) -> None:
        if not raw:
            return
        value = html_lib.unescape(str(raw).strip())
        if not value or value.startswith("data:") or value.startswith("javascript:"):
            return
        full = self._abs(value)
        if not full or full in seen:
            return
        seen.add(full)
        urls.append(full)

    def page_count(self, comic_id: str, chapter_id: str, order: int = 0) -> int:
        return len(self.pages(comic_id, chapter_id))

    def page(self, comic_id: str, chapter_id: str, order: int, index: int, width: int = 0) -> bytes:
        urls = self.pages(comic_id, chapter_id)
        if index < 0 or index >= len(urls):
            raise NetworkError("页码超出范围")
        url = self._abs(urls[index])
        # 缓存键带规则版本：站点改图 / 修复防盗链后递增 version 即可让旧图失效
        version = str(self.rule.get("version") or "")
        key = "rule-" + hashlib.sha1((version + "\n" + url).encode("utf-8")).hexdigest()
        cached = _cache_read(key)
        if cached:
            return cached
        # 部分站点（如 dm5）图片防盗链要求 Referer 精确指向当前章节；
        # 微信 mmbiz 图床则相反：带站点 Referer 会返回「未经允许不可引用」占位图，
        # pageNoReferer 声明后图片请求不发送 Referer。
        imp = str(self.rule.get("impersonate") or "").strip().lower()
        # 部分站点（如 komiic）每张图需要独立的临时票据：pageApi 生成的图片 URL
        # 可附加 ?__mb_ticket__=xxx，这里拆出来放入 imageTicketHeader 指定的请求头，
        # 再移除该参数，避免票据混入缓存键与真实请求地址。
        headers = self._page_headers(comic_id, chapter_id)
        ticket_header = str(self.rule.get("imageTicketHeader") or "").strip()
        page_key = ""  # mojoin 等加密图片：从 fragment 提取的解密 key
        if ticket_header or str(self.rule.get("imageDecode") or "") == "mojoin":
            parsed = urllib.parse.urlsplit(url)
            # 票据/密钥放在 fragment 里（#__mb_ticket__=xxx / #__mb_key__=xxx），
            # 不参与真实 HTTP 请求，避免 JWT/base64 里的 = + / 等字符在 query 中被破坏
            ticket = ""
            m = re.search(r"__mb_ticket__=([^&]+)", parsed.fragment)
            if m:
                ticket = urllib.parse.unquote(m.group(1))
            m2 = re.search(r"__mb_key__=([^&]+)", parsed.fragment)
            if m2:
                page_key = urllib.parse.unquote(m2.group(1))
            if ticket:
                headers[ticket_header] = ticket
            if ticket or page_key:
                url = urllib.parse.urlunsplit(
                    (parsed.scheme, parsed.netloc, parsed.path,
                     parsed.query, "")
                )
        data, ctype = _http_get(url, headers, timeout=30, source_id=self.id,
                                impersonate=imp)
        if not data:
            raise NetworkError("章节图片为空")
        # 禁漫天堂等站点图片经 scramble 打乱，需按 album id + 文件名还原
        if self.rule.get("imageDecode"):
            data = self._decode_page(url, data, page_key)
        _cache_write(key, data, ctype)
        return data

    def _page_referer(self, comic_id: str, chapter_id: str) -> str:
        """图片请求的 Referer：pageReferer 模板优先，否则回退作品详情地址。"""
        if self.rule.get("pageNoReferer"):
            return ""
        ref_tpl = str(self.rule.get("pageReferer") or "")
        if ref_tpl:
            return ref_tpl.replace("{chapter}", self._abs(chapter_id)).replace("{base}", self.base)
        return self._abs(comic_id)

    def _page_headers(self, comic_id: str, chapter_id: str) -> dict:
        """图片请求头：按 pageReferer 设定 Referer，pageNoReferer 时彻底去掉。"""
        headers = self._headers(self._page_referer(comic_id, chapter_id))
        if self.rule.get("pageNoReferer"):
            for key in list(headers.keys()):
                if key.lower() == "referer":
                    headers.pop(key, None)
        return headers

    @staticmethod
    def _sniff_image_type(data: bytes) -> str:
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:4] == b"GIF8":
            return "image/gif"
        return "image/jpeg"

    def page_stream(self, comic_id: str, chapter_id: str, order: int, index: int):
        """流式返回图片字节：能直接透传时边下边发，需要解密/缓存时整块产出。

        返回 (bytes | generator, content_type)。genrator 只适用于无需 imageDecode、
        无需写缓存、无需重试后处理的纯透传场景，否则退回完整字节。
        """
        urls = self.pages(comic_id, chapter_id)
        if index < 0 or index >= len(urls):
            raise NetworkError("页码超出范围")
        url = self._abs(urls[index])
        version = str(self.rule.get("version") or "")
        key = "rule-" + hashlib.sha1((version + "\n" + url).encode("utf-8")).hexdigest()
        cached = _cache_read(key)
        if cached:
            return cached, self._sniff_image_type(cached)

        if self.rule.get("imageDecode") or self.rule.get("imageTicketHeader"):
            # 需要解密 / 票据头 → 退回完整字节路径
            data = self.page(comic_id, chapter_id, order, index)
            return data, self._sniff_image_type(data)

        headers = self._page_headers(comic_id, chapter_id)
        def gen():
            buf = io.BytesIO()
            try:
                req = urllib.request.Request(
                    urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%"), headers=headers
                )
                opener = _opener_for(self.id)
                with opener.open(req, timeout=30) as resp:
                    enc = (resp.headers.get("Content-Encoding") or "").strip().lower()
                    if enc:
                        # 有 gzip 等编码时先整块解压，走完整路径更稳妥
                        raw = _decompress(resp.read(), enc)
                        buf.write(raw)
                        yield raw
                        _cache_write(key, raw)
                        return
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        buf.write(chunk)
                        yield chunk
                data = buf.getvalue()
                if data:
                    _cache_write(key, data)
            except Exception as exc:  # noqa: BLE001
                # 流中途出错：已发出的字节无法收回，靠前端 onerror 兜底
                raise NetworkError(f"图片请求失败：{exc}") from exc
        # 先返回生成器，让响应边下边发
        return gen(), "image/jpeg"

    def _decode_page(self, url: str, data: bytes, page_key: str = "") -> bytes:
        """按规则 imageDecode 声明的解码方式还原图片字节。"""
        mode = str(self.rule.get("imageDecode") or "").strip().lower()
        if mode in ("scramble", "jm", "jmcomic", "18comic"):
            # 图片 URL：https://cdn-msp.{domain}/media/photos/{photo_id}/{filename}
            found = re.search(r"/media/photos/(\d+)/([^/?#]+)", url, re.I)
            if found:
                try:
                    aid = int(found.group(1))
                except ValueError:
                    return data
                return formats.descramble_photo(data, aid, found.group(2))
        if mode == "mojoin":
            return self._decode_mojoin(data, page_key)
        return data

    def _decode_mojoin(self, data: bytes, page_key: str) -> bytes:
        """mojoin 图片双层 AES-CBC 解密。

        前端逻辑（ImageDecode chunk + worker/AESDecrypt.js）：
          1. SHA512(access_token) 取 hex，前 64 字符作 AES key、第 30~62 字符作 iv；
          2. 用该 key/iv AES-CBC-PKCS7 解密图片的 key 字段（base64），
             得到 "真实key:真实iv"（hex，冒号分隔）；
          3. 用真实 key/iv AES-CBC-PKCS7 解密图片数据，结果是
             "data:image/xxx;base64,...." 的 data URI，取逗号后 base64 解码。
        access_token 未登录时前端用固定值 "freereadingcomicstar"。
        """
        if not page_key:
            return data
        token = str(self.rule.get("accessToken") or "freereadingcomicstar")
        digest = hashlib.sha512(token.encode("utf-8")).hexdigest()
        outer_key = bytes.fromhex(digest[:64])
        outer_iv = bytes.fromhex(digest[30:62])
        try:
            from Crypto.Cipher import AES
            from Crypto.Util.Padding import unpad
        except Exception:  # noqa: BLE001 - 依赖缺失时原样返回
            return data
        try:
            raw_key = base64.b64decode(page_key)
            inner = unpad(
                AES.new(outer_key, AES.MODE_CBC, outer_iv).decrypt(raw_key), 16
            ).decode("utf-8", "ignore")
            real_key_hex, real_iv_hex = inner.split(":", 1)
            plain = unpad(
                AES.new(bytes.fromhex(real_key_hex), AES.MODE_CBC,
                        bytes.fromhex(real_iv_hex)).decrypt(data), 16
            )
        except Exception:  # noqa: BLE001 - 解密失败时保留原始数据
            return data
        text = plain.decode("utf-8", "ignore")
        if "," in text and text.startswith("data:"):
            try:
                return base64.b64decode(text.split(",", 1)[1])
            except Exception:  # noqa: BLE001
                return data
        return data

    def cover_bytes(self, url: str, fresh: bool = False) -> Optional[bytes]:
        if not url:
            return None
        full = self._abs(url)
        key = "rule-cover-" + hashlib.sha1(full.encode("utf-8")).hexdigest()
        if not fresh:
            cached = _cache_read(key)
            if cached:
                return cached
        imp = str(self.rule.get("impersonate") or "").strip().lower()
        try:
            data, ctype = _http_get(full, self._headers(self.base + "/"), timeout=25,
                                    source_id=self.id, impersonate=imp)
        except Exception:
            # 图标是站点静态资源，部分 CDN 会拒绝默认 urllib 的 TLS 指纹；
            # 规则本身可能没有声明 impersonate（避免影响搜索/章节），这里单独用
            # Chrome 指纹重试一次，失败再交给前端显示首字兜底。
            if imp:
                return None
            try:
                data, ctype = _http_get(full, self._headers(self.base + "/"), timeout=25,
                                        source_id=self.id, impersonate="chrome")
            except Exception:
                return None
        if data:
            _cache_write(key, data, ctype)
        return data

    def test(self) -> dict:
        try:
            if self.rule.get("listPattern") and (self.rule.get("listPath") or self.rule.get("searchPath")):
                items = self.search("")
                return {"ok": True, "message": f"{self.name}：解析到 {len(items)} 条漫画"}
            text = self._fetch(self.base)
            return {"ok": True, "message": f"{self.name}：站点可访问（{len(text)} 字节）"}
        except NetworkError as exc:
            return {"ok": False, "message": f"{self.name}：{exc}"}


# ------------------------------------------------------------- 工具 -------


NET_CACHE_DIR = os.path.join(config.CACHE_DIR, "network")
NET_CACHE_TTL = int(os.environ.get("COMIC_NET_CACHE_DAYS", "7")) * 86400
NET_CACHE_MAX = int(os.environ.get("COMIC_NET_CACHE_MB", "512")) * 1024 * 1024
_last_sweep = 0.0
_hit_flag = threading.local()


def reset_cache_flag() -> None:
    """每次请求前重置命中标记，避免同线程复用时串味。"""
    _hit_flag.hit = False


def last_cache_hit() -> bool:
    return bool(getattr(_hit_flag, "hit", False))


def _cache_sweep(force: bool = False) -> None:
    """清理过期文件；总量超限时按最近未使用（mtime）淘汰到 80%。"""
    global _last_sweep
    now = time.time()
    if not force and now - _last_sweep < 3600:
        return
    _last_sweep = now
    entries: list[tuple[float, int, str]] = []
    total = 0
    try:
        with os.scandir(NET_CACHE_DIR) as it:
            for entry in it:
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if not entry.is_file():
                    continue
                if now - st.st_mtime > NET_CACHE_TTL:
                    try:
                        os.remove(entry.path)
                        continue
                    except OSError:
                        pass
                entries.append((st.st_mtime, st.st_size, entry.path))
                total += st.st_size
    except OSError:
        return
    if total <= NET_CACHE_MAX:
        return
    entries.sort(key=lambda item: item[0])
    for _mtime, size, path in entries:
        if total <= NET_CACHE_MAX * 0.8:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            continue


def _cache_read(key: str) -> Optional[bytes]:
    _hit_flag.hit = False
    path = os.path.join(NET_CACHE_DIR, key + ".bin")
    if not os.path.isfile(path):
        return None
    try:
        age = time.time() - os.path.getmtime(path)
        if age >= NET_CACHE_TTL:
            os.remove(path)
            return None
        with open(path, "rb") as fh:
            data = fh.read()
        _hit_flag.hit = True
        # 刷新 mtime 作为 LRU 依据，避免热点缓存被容量清理优先淘汰
        if age > 3600:
            try:
                os.utime(path, None)
            except OSError:
                pass
        return data
    except OSError:
        return None


def _cache_write(key: str, data: bytes, _ctype: str = "") -> None:
    os.makedirs(NET_CACHE_DIR, exist_ok=True)
    path = os.path.join(NET_CACHE_DIR, key + ".bin")
    tmp = path + ".tmp" + str(os.getpid())
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)  # 原子替换：多 worker 并发写同一 key 也不会出现半截文件
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    _cache_sweep()


# ------------------------------------------------- 页面列表缓存与解析锁 ----
# 阅读器打开一章会并发请求多张图片，每张都要「章节 URL → 图片地址列表」。
# 这里把解析结果写入内存 + 磁盘（跨进程重启可用），并按章节串行化解析，
# 避免同一章在大并发下被重复请求几十次。
PAGES_CACHE_TTL = int(os.environ.get("COMIC_NET_PAGES_TTL", "1800"))
PAGE_LIST_DIR = os.path.join(NET_CACHE_DIR, "lists")
PAGE_LIST_TTL = int(os.environ.get("COMIC_NET_LIST_HOURS", "12")) * 3600

_SOURCE_CACHE: dict[str, tuple[str, "RuleSource"]] = {}
_SOURCE_CACHE_LOCK = threading.Lock()
_PAGE_LOCKS: dict[str, threading.Lock] = {}
_PAGE_LOCKS_LOCK = threading.Lock()


def _page_lock(source_id: str, chapter_url: str) -> threading.Lock:
    key = str(source_id) + "|" + str(chapter_url)
    with _PAGE_LOCKS_LOCK:
        lock = _PAGE_LOCKS.get(key)
        if lock is None:
            if len(_PAGE_LOCKS) > 512:
                _PAGE_LOCKS.clear()
            lock = threading.Lock()
            _PAGE_LOCKS[key] = lock
        return lock


def _page_list_path(source_id: str, chapter_url: str, version: str = "") -> str:
    digest = hashlib.sha1((str(source_id) + "\n" + str(chapter_url) + "\n" + str(version)).encode("utf-8")).hexdigest()
    return os.path.join(PAGE_LIST_DIR, digest + ".json")


def _page_list_read(source_id: str, chapter_url: str, version: str = "",
                    ttl: int = PAGE_LIST_TTL) -> list[str]:
    path = _page_list_path(source_id, chapter_url, version)
    try:
        if time.time() - os.path.getmtime(path) >= (ttl if ttl and ttl > 0 else 0):
            os.remove(path)
            return []
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    urls = data.get("urls") if isinstance(data, dict) else None
    if not isinstance(urls, list):
        return []
    return [str(u) for u in urls if isinstance(u, str) and u]


def _page_list_write(source_id: str, chapter_url: str, urls: list[str], version: str = "") -> None:
    if not urls:
        return
    os.makedirs(PAGE_LIST_DIR, exist_ok=True)
    path = _page_list_path(source_id, chapter_url, version)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"t": time.time(), "chapter": chapter_url, "urls": urls}, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _http_get(url: str, headers: dict, timeout: int = 30, source_id: str = "",
              impersonate: str = "") -> tuple[bytes, str]:
    # 部分站点的图片路径含中文（如知音漫客 /comic/T/偷星九月天/...）；
    # urllib/http.client 只接受 ASCII，先对非 ASCII 字符做百分号编码。
    url = urllib.parse.quote(str(url), safe=":/?#[]@!$&'()*+,;=%")
    if _HAS_CFFI and impersonate and impersonate not in ("0", "false", "no", "off"):
        try:
            proxies = proxy_mod.proxy_urls_for_cffi(_proxy_for_source(source_id))
        except proxy_mod.ProxyError:
            proxies = {}
        try:
            resp = cffi_requests.get(
                url,
                headers=headers,
                proxies=proxies or None,
                timeout=timeout,
                impersonate=impersonate,
                allow_redirects=True,
            )
        except Exception as exc:
            raise NetworkError(f"图片请求失败：{exc}") from exc
        if resp.status_code >= 400:
            raise NetworkError(f"图片请求失败 HTTP {resp.status_code}")
        ctype = resp.headers.get("Content-Type", "image/jpeg")
        raw = _decompress(resp.content, (resp.headers.get("Content-Encoding") or "").strip().lower())
        return raw, ctype
    req = urllib.request.Request(url, headers=headers)
    try:
        opener = _opener_for(source_id)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
            encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
            return _decompress(raw, encoding), resp.headers.get("Content-Type", "image/jpeg")
    except urllib.error.HTTPError as exc:
        raise NetworkError(f"图片请求失败 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NetworkError(f"图片请求失败：{exc}") from exc


# ------------------------------------------------------------- 注册 -------


DEMO = DemoSource()


# ---------------------------------------------------------------- 规则文件夹 --
# 规则源不再内置在代码中：从 rules 文件夹读取 *.json（data/rules 优先，其次项目 rules/）。
RULES_DIRS = [
    os.path.join(config.DATA_DIR, "rules"),
    os.path.join(config.BASE_DIR, "rules"),
]

# 用户在界面上切换的启停状态：仅在对应规则文件未修改时生效，
# 修改 rules/*.json 后以文件中的 enabled 为准。
RULE_STATE_PATH = os.path.join(config.DATA_DIR, "rule_state.json")


def _load_rule_state() -> dict:
    try:
        with open(RULE_STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_rule_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(RULE_STATE_PATH), exist_ok=True)
        tmp = RULE_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, RULE_STATE_PATH)
    except OSError:
        pass


_MTIME_LOCK = threading.Lock()
_MTIME_CACHE: Optional[tuple[float, dict[str, float]]] = None


def _rule_file_mtimes(force: bool = False) -> dict[str, float]:
    """每个规则 id 对应文件最后修改时间，用于判断规则文件是否被手动改过。

    要拿到 id 必须解析规则文件（19 个 JSON 约 130ms），而 effective_rules 每次
    都会调用它。这里做短缓存，保存设置时用 force=True 取最新值。
    """
    global _MTIME_CACHE
    now = time.time()
    if not force:
        with _MTIME_LOCK:
            cached = _MTIME_CACHE
            if cached is not None and now - cached[0] < _PRESET_TTL:
                return dict(cached[1])
    out: dict[str, float] = {}
    for folder in RULES_DIRS:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith(".json"):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                mtime = os.path.getmtime(path)
            except (OSError, ValueError):
                continue
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                if isinstance(item, dict) and item.get("id"):
                    out.setdefault(str(item["id"]), mtime)
    with _MTIME_LOCK:
        _MTIME_CACHE = (now, out)
    return dict(out)


def remember_rule_states(rules: list[dict]) -> None:
    """记录界面保存时的启停状态与文件时间，文件被修改后自动失效。"""
    mtimes = _rule_file_mtimes(force=True)
    state = _load_rule_state()
    for item in rules:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        if not rid:
            continue
        state[rid] = {
            "enabled": item.get("enabled") is not False,
            "fileMtime": mtimes.get(rid),
        }
    _save_rule_state(state)


def _read_rule_files() -> list[dict]:
    """读取规则文件夹：每个 *.json 可为一个规则对象或规则数组，同 id 以 data/rules 为准。"""
    out: list[dict] = []
    seen: set[str] = set()
    for folder in RULES_DIRS:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith(".json"):
                continue
            try:
                with open(os.path.join(folder, name), "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except (OSError, ValueError):
                continue
            items = raw if isinstance(raw, list) else [raw]
            for item in items:
                if not isinstance(item, dict):
                    continue
                rid = str(item.get("id") or "").strip()
                if not rid or not str(item.get("baseUrl") or "").strip() or rid in seen:
                    continue
                item = dict(item)
                item.setdefault("name", rid)
                seen.add(rid)
                out.append(item)
    return out


_PRESET_LOCK = threading.Lock()
# (缓存时间, 文件指纹, 规则列表)；TTL 内不碰磁盘，过期后按指纹校验一次
_PRESET_CACHE: Optional[tuple[float, tuple, list[dict]]] = None
_PRESET_TTL = float(os.environ.get("COMIC_NET_RULES_TTL", "8"))


def _rule_files_stamp() -> tuple:
    """规则文件指纹：路径 + mtime + 大小，任一文件改动都会让缓存失效。"""
    stamp: list[tuple] = []
    for folder in RULES_DIRS:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith(".json"):
                continue
            path = os.path.join(folder, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            stamp.append((path, info.st_mtime_ns, info.st_size))
    return tuple(stamp)


def preset_rules() -> list[dict]:
    """规则文件夹内的全部源（rules/*.json）。

    19 个规则文件每次请求都重新读取 + 解析要 80ms，而 get_source / 源列表在
    打开详情页时会被调用多次，累计上百毫秒。这里按文件指纹缓存，规则改动后自动失效。
    """
    global _PRESET_CACHE
    now = time.time()
    with _PRESET_LOCK:
        cached = _PRESET_CACHE
        # 短 TTL 内直接返回：规则目录在网络盘上时，连 stat 都要几十毫秒
        if cached is not None and now - cached[0] < _PRESET_TTL:
            return [dict(item) for item in cached[2]]
    stamp = _rule_files_stamp()
    with _PRESET_LOCK:
        cached = _PRESET_CACHE
        if cached is not None and cached[1] == stamp:
            _PRESET_CACHE = (now, stamp, cached[2])
            return [dict(item) for item in cached[2]]
    rules = _read_rule_files()
    with _PRESET_LOCK:
        _PRESET_CACHE = (now, stamp, rules)
    return [dict(item) for item in rules]


def _apply_site_overrides(rules: list[dict]) -> list[dict]:
    """应用界面里切换过的网站（settings.ruleSites），不动规则文件本身。"""
    settings = config.load_settings()
    overrides = settings.get("ruleSites")
    if not isinstance(overrides, dict) or not overrides:
        return rules
    out: list[dict] = []
    for item in rules:
        picked = str(overrides.get(str(item.get("id"))) or "").strip()
        if picked:
            item = dict(item)
            item["baseUrl"] = picked
            meta = item.get("meta")
            if isinstance(meta, dict) and meta.get("logo"):
                # 换站后旧的 favicon 不再适用，改由新站 favicon 兜底
                meta = dict(meta)
                if _is_stale_favicon(str(meta.get("logo")), picked, item.get("sites")):
                    meta.pop("logo", None)
                item["meta"] = meta
        out.append(item)
    return out


def effective_rules() -> list[dict]:
    """文件夹规则 + 用户设置合并：文件夹中新增的源会自动出现，启停与编辑以设置为准。"""
    folder = {str(item.get("id")): item for item in preset_rules()}
    rules = config.load_settings().get("networkRules")
    if not isinstance(rules, list):
        return _apply_site_overrides(list(folder.values()))
    state = _load_rule_state()
    mtimes = _rule_file_mtimes()
    out: list[dict] = []
    seen: set[str] = set()
    for item in rules:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        if not rid or rid in seen:
            continue
        seen.add(rid)
        base = dict(folder.get(rid) or {})
        file_enabled = base.get("enabled")
        merged = dict(base)
        merged.update(item)
        # 启停优先级：界面确认过且规则文件未变 > 规则文件 > 旧设置
        st = state.get(rid)
        if isinstance(st, dict) and mtimes.get(rid) is not None and st.get("fileMtime") == mtimes.get(rid):
            merged["enabled"] = bool(st.get("enabled"))
        elif file_enabled is not None:
            merged["enabled"] = file_enabled
        out.append(merged)
    for rid, rule in folder.items():
        if rid not in seen:
            out.append(dict(rule))
    return _apply_site_overrides(out)


def _rule_sources() -> list[RuleSource]:
    rules = effective_rules()
    out: list[RuleSource] = []
    seen: set[str] = set()
    presets = {item["id"]: item for item in preset_rules()}
    for item in rules:
        # enabled=false 表示用户停用该源：仍在设置中展示，但不参与搜索与列表
        if item.get("enabled") is False:
            continue
        preset = presets.get(item.get("id"))
        # 内置模板升级后自动替换旧版规则，同时保留用户的启用 / 停用状态
        if preset and item.get("version") != preset.get("version"):
            upgraded = dict(preset)
            if "enabled" in item:
                upgraded["enabled"] = item["enabled"]
            item = upgraded
        try:
            source = _reuse_source(item)
        except NetworkError:
            continue
        if source.id in seen:
            continue
        seen.add(source.id)
        out.append(source)
    return out


def _reuse_source(rule: dict) -> RuleSource:
    """复用同一规则的 RuleSource 实例，保住详情/章节/页面列表的内存缓存。

    早期实现每次请求都新建实例，缓存随实例一起丢弃，导致阅读时每取一张图
    都要重新解析整章页面列表（dm5 甚至要跑几十次接口），表现就是卡死。
    """
    rid = str(rule.get("id") or "").strip()
    try:
        signature = json.dumps(rule, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 规则里出现不可序列化值时退化为不缓存
        return RuleSource(rule)
    with _SOURCE_CACHE_LOCK:
        cached = _SOURCE_CACHE.get(rid)
        if cached and cached[0] == signature:
            return cached[1]
    source = RuleSource(rule)
    with _SOURCE_CACHE_LOCK:
        _SOURCE_CACHE[rid] = (signature, source)
    return source


def reload_source(source_id: str) -> dict:
    """重新从磁盘加载某源规则并清空其缓存，返回最新源信息。

    手动「重新获取站点资源」：规则文件改动后无需重启服务，也把该源残留的
    详情 / 章节 / 页面 / 搜索 / 登录缓存一并清掉，保证下次访问是全新抓取。
    """
    rid = str(source_id or "").strip()
    if not rid:
        raise NetworkError("缺少源 id")
    # 1) 清掉规则文件夹指纹与 mtime 缓存，让 effective_rules 重新读盘
    global _PRESET_CACHE, _MTIME_CACHE
    with _PRESET_LOCK:
        _PRESET_CACHE = None
    with _MTIME_LOCK:
        _MTIME_CACHE = None
    # 2) 清掉该源的实例缓存，强制按新规则重建 RuleSource
    with _SOURCE_CACHE_LOCK:
        _SOURCE_CACHE.pop(rid, None)
    # 3) 重建并返回最新信息
    rules = {str(item.get("id")): item for item in effective_rules()}
    rule = rules.get(rid)
    if rule is None:
        raise NetworkError(f"未找到源：{rid}")
    source = _reuse_source(rule)
    return source.info()


def list_sources() -> list[dict]:
    items = [source.info() for source in _rule_sources()]
    settings = config.load_settings()
    # 网络源设置页的两个分组同时决定源在「网络漫画」里的顺序：
    # direct 在前、proxy 在后；组内按界面拖动后的顺序。
    groups = settings.get("networkGroups")
    if isinstance(groups, dict):
        direct = [str(v) for v in (groups.get("direct") or []) if str(v).strip()]
        proxy = [str(v) for v in (groups.get("proxy") or []) if str(v).strip()]
        proxy_set = set(proxy)
        pos: dict[str, int] = {}
        for sid in direct:
            pos.setdefault(sid, len(pos))
        # direct 未显式列出的源（包括新加的规则）排在已列出的 direct 之后、proxy 之前
        for item in items:
            sid = str(item.get("id"))
            if sid not in pos and sid not in proxy_set:
                pos[sid] = len(pos)
        for sid in proxy:
            pos.setdefault(sid, len(pos))
        items.sort(key=lambda item: pos.get(str(item.get("id")), len(pos) + 1))
    per_source = settings.get("sourceProxy") or {}
    for item in items:
        sid = item.get("id")
        entry = per_source.get(sid) if isinstance(per_source, dict) else None
        item["proxy"] = dict(entry) if isinstance(entry, dict) else dict(config.DEFAULT_SETTINGS["proxy"])
        # 标注该源实际是否走代理（单源 or 全局）
        item["proxyActive"] = _proxy_active(sid)
    return items


def _proxy_active(source_id: str) -> bool:
    """该源当前是否有生效的代理（单源优先，回退全局）。"""
    try:
        return _proxy_for_source(source_id) is not None
    except Exception:
        return False


def search_all(query: str, filters: Optional[dict] = None) -> list[NetComic]:
    """聚合全部规则源搜索，单源失败不影响其它源。"""
    items: list[NetComic] = []
    seen: set[tuple[str, str]] = set()
    for source in _rule_sources():
        try:
            found = source.search(query, filters)
        except Exception:
            continue
        for item in found:
            key = (item.source, item.id)
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
    return items


_HEALTH_CACHE: dict[str, tuple[float, list[dict]]] = {}
_HEALTH_LOCK = threading.Lock()


def health(force: bool = False) -> list[dict]:
    """各规则源连通性探测：返回延迟毫秒 / 是否可用 / 失败原因。

    探测整体可能耗时（代理源超时可达 15s），结果做 30s 内存缓存，
    避免前端反复进入设置页 / 网络页时重复等待。
    """
    with _HEALTH_LOCK:
        cached = _HEALTH_CACHE.get("h")
        if cached and not force and time.time() - cached[0] < 30:
            return cached[1]
    sources = _rule_sources()
    if not sources:
        return []

    def probe(src: RuleSource) -> dict:
        start = time.time()
        try:
            src._fetch(src.rule.get("listPath") or "/")
            return {
                "id": src.id,
                "ok": True,
                "ms": int((time.time() - start) * 1000),
                # base 可能因主站故障切到镜像，前端可据此提示当前实际使用站点
                "site": src.base,
            }
        except Exception as exc:  # noqa: BLE001 - 返回给前端展示
            return {
                "id": src.id,
                "ok": False,
                "ms": int((time.time() - start) * 1000),
                "error": str(exc)[:200],
            }

    pool = ThreadPoolExecutor(max_workers=min(6, len(sources)))
    futures = [(src, pool.submit(probe, src)) for src in sources]
    out: list[dict] = []
    for src, fut in futures:
        try:
            out.append(fut.result(timeout=15))
        except FuturesTimeout:
            out.append({"id": src.id, "ok": False, "ms": 15000, "error": "请求超时"})
        except Exception as exc:  # noqa: BLE001
            out.append({"id": src.id, "ok": False, "ms": 0, "error": str(exc)[:200]})
    pool.shutdown(wait=False)
    with _HEALTH_LOCK:
        _HEALTH_CACHE["h"] = (time.time(), out)
    return out


def get_source(source_id: str) -> NetworkSource:
    if source_id == DEMO.id:
        return DEMO
    for source in _rule_sources():
        if source.id == source_id:
            return source
    raise NetworkError(f"未知的漫画源: {source_id}")


def sync_rule_sites(rules: list[dict]) -> None:
    """规则编辑保存后，把每个源的 baseUrl 同步到 ruleSites（切换网站记录）。

    这样「网络源设置」里改的站点和主界面「切换网站」下拉框看到的站点始终一致，
    避免两套存储（networkRules.baseUrl vs ruleSites）打架。
    """
    if not isinstance(rules, list):
        return
    settings = config.load_settings()
    sites = settings.get("ruleSites")
    sites = dict(sites) if isinstance(sites, dict) else {}
    changed = False
    for item in rules:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        base = RuleSource._norm_base(str(item.get("baseUrl") or ""))
        if not rid or not base:
            continue
        if sites.get(rid) != base:
            sites[rid] = base
            changed = True
    if changed:
        config.save_settings({"ruleSites": sites})


def set_site(source_id: str, url: str) -> dict:
    """切换源的网站（镜像域）：先探测新站能否取到列表，再写入设置。"""
    rule = next((item for item in effective_rules() if str(item.get("id")) == source_id), None)
    if not rule:
        raise NetworkError(f"未知的漫画源: {source_id}")
    base = RuleSource._norm_base(url)
    if not base:
        raise NetworkError("请选择要切换的网站")
    candidates = {RuleSource._norm_base(item) for item in (rule.get("sites") or []) if str(item).strip()}
    if candidates and base not in candidates:
        raise NetworkError("该网站不在当前源的站点列表中")
    probe = RuleSource(dict(rule, baseUrl=base))
    try:
        items = probe.search("")
    except NetworkError as exc:
        raise NetworkError(f"该网站当前无法访问：{exc}") from exc
    if not items:
        raise NetworkError("该网站没有返回可用内容，已保持原站点")
    settings = config.load_settings()
    overrides = settings.get("ruleSites")
    overrides = dict(overrides) if isinstance(overrides, dict) else {}
    overrides[source_id] = base
    # 同步更新 networkRules 里的 baseUrl（若该源被用户编辑过），
    # 保证「切换网站」与「网络源设置」两处看到的是同一个站点。
    patch: dict = {"ruleSites": overrides}
    net_rules = settings.get("networkRules")
    if isinstance(net_rules, list):
        changed = False
        for item in net_rules:
            if isinstance(item, dict) and str(item.get("id")) == source_id:
                if item.get("baseUrl") != base:
                    item["baseUrl"] = base
                    changed = True
        if changed:
            patch["networkRules"] = net_rules
    config.save_settings(patch)
    return {"id": source_id, "baseUrl": base, "count": len(items)}


def preset_source(source_id: str) -> Optional[NetworkSource]:
    """按规则文件夹中的同名源构造临时源：用于源图标预览。"""
    for preset in preset_rules():
        if preset.get("id") == source_id:
            try:
                return RuleSource(dict(preset))
            except NetworkError:
                return None
    return None
