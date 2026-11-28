"""运行时配置：环境变量 + data/settings.json（可热更新）。"""
from __future__ import annotations

import json
import os
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.abspath(os.environ.get("COMIC_DATA", os.path.join(BASE_DIR, "data")))
STATIC_DIR = os.path.join(BASE_DIR, "static")

COVER_DIR = os.path.join(DATA_DIR, "covers")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")
DB_PATH = os.path.join(DATA_DIR, "comicbox.db")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")

HOST = os.environ.get("COMIC_HOST", "0.0.0.0")
PORT = int(os.environ.get("COMIC_PORT", "7788"))
# uvicorn worker 数：默认 1；多 worker 能显著提升图片中转/章节解析的并发吞吐。
# 规则解析缓存与章节解析锁为进程内实现，多 worker 不共享（有磁盘缓存兜底，功能不受影响）。
WORKERS = int(os.environ.get("COMIC_WORKERS", "1"))
PASSWORD = os.environ.get("COMIC_PASSWORD", "")
TITLE = os.environ.get("COMIC_TITLE", "漫匣 ComicBox")
SESSION_DAYS = int(os.environ.get("COMIC_SESSION_DAYS", "30"))
# 允许浏览 / 挂载的根目录（用于“添加书库”的目录选择器）
# 漫画放 /comic、写真放 /photo，两者分开，互不混在一起
ROOTS = [os.path.realpath(p) for p in os.environ.get("COMIC_ROOTS", "/comic:/photo").split(os.pathsep) if p]

DEFAULT_SETTINGS = {
    "theme": "system",
    "accent": "indigo",
    "locale": "zh-CN",
    "pageFit": "width",
    "readingMode": "vertical",
    "direction": "ltr",
    "doublePage": False,
    "doubleTapZoom": True,
    # 网络阅读器预加载策略："all"=进入章节按序加载全部图片；"window"=仅加载当前页附近
    "preloadMode": "all",
    "chapterSort": "asc",
    "excludeDirs": [".git", "@eaDir", "__MACOSX", "#recycle", "node_modules"],
    "scanOnStart": True,
    "homeContinue": True,
    "homeRecent": True,
    "homeReading": True,
    # None 表示尚未配置：默认使用 rules 文件夹中的源；保存空数组 [] 表示显式移除全部
    "networkRules": None,
    # 界面里切换过的网站：{源 id: 站点地址}，覆盖规则文件里的 baseUrl
    "ruleSites": {},
    # 网络源设置页的两个分组及组内顺序；direct=不需要代理，proxy=需要代理。
    # 未列出的源会自动追加到 direct 末尾。
    "networkGroups": {
        "direct": [],
        "proxy": [
            "8comic", "dumanwu", "jmcomic", "hitomi", "komiic",
            "mojoin", "webtoons", "wnacg"
        ],
    },
    # ---- 全局网络代理（默认关闭）----
    # 结构见 app/proxy.py 的 ProxyConfig：enabled/protocol/host/port/username/password/link
    "proxy": {
        "enabled": False,
        "protocol": "http",
        "host": "",
        "port": 0,
        "username": "",
        "password": "",
        "link": "",
    },
    # 单源独立代理：{源 id: ProxyConfig}，优先于全局代理
    "sourceProxy": {},
    # 站点账号：{源 id: {username, password}}，仅保存在本地 settings，不写入规则文件
    "siteAccounts": {},
    "firstRun": True,
    # ---- 书库识别规则（每行一个正则，可留空恢复默认）----
    "ruleChapterFolders": "\n".join([
        r"第\s*\d+(?:\.\d+)?\s*[话話回集章]",
        r"(?:ch(?:apter|p)?|ep(?:isode)?|c)\.?\s*[-_#]?\s*\d+",
        r"(?:sp|extra|omake|special)\s*\d*",
        r"^\d{1,5}$",
        r"^\d{3,5}[-_]\d{1,5}$",
    ]),
    "ruleVolumeFolders": "\n".join([
        r"^(?:vol(?:ume)?|v|tome|t|book)\.?\s*[-_ ]?\d+(?:\.\d+)?(?:[-–]\d+)?$",
        r"^第\s*\d+\s*[卷册冊巻集]$",
        r"^\d+\s*[卷册冊巻]$",
        r"^(?:season|시즌)\s*\d+$",
        r"^\d+(?:\.\d+)?$",
    ]),
    "ruleCoverNames": "cover, folder, poster, front, 封面",
    # ---- 写真识别规则（正则需保留默认的捕获组）----
    "rulePhotoStudio": r"^\s*(?:\[([^\]]+)\]|【([^】]+)】)",
    "rulePhotoDate": r"(?<!\d)((?:19|20)\d{2})[.\-/年](\d{1,2})[.\-/月](\d{1,2})(?!\d)",
    "rulePhotoNo": r"(?i)(?<![a-z])no\.?\s*(\d{2,6})(?!\d)",
    "rulePhotoSplit": r"\s*(?:&|＆|＋|\+|、|，|,|/|／)\s*",
    "rulePhotoTags": r"(?i)\b(?:photo|photoset|gravure|digital|hd|raw|set)\b|写真|套图|高清|原图|无修",
}

_lock = threading.RLock()
_cache: dict | None = None
_cache_mtime: float | None = None


def ensure_dirs() -> None:
    for d in (DATA_DIR, COVER_DIR, CACHE_DIR, THUMB_DIR,
              os.path.join(DATA_DIR, "rules"), os.path.join(DATA_DIR, "language")):
        os.makedirs(d, exist_ok=True)
    # 漫画根目录不存在时尝试创建（容器里挂载点已存在时无影响；只读挂载会忽略失败）
    if os.name == "posix":
        for root in ROOTS:
            try:
                os.makedirs(root, exist_ok=True)
            except OSError:
                pass


def load_settings() -> dict:
    global _cache, _cache_mtime
    with _lock:
        # 外部直接改 settings.json（如手动同步 / 挂载盘覆盖）后，按文件 mtime 自动失效缓存，
        # 避免进程长期持有旧配置（否则改文件不生效，必须重启）。
        try:
            mtime = os.path.getmtime(SETTINGS_PATH) if os.path.isfile(SETTINGS_PATH) else None
        except OSError:
            mtime = None
        if _cache is None or mtime != _cache_mtime:
            data = dict(DEFAULT_SETTINGS)
            if os.path.isfile(SETTINGS_PATH):
                try:
                    with open(SETTINGS_PATH, "r", encoding="utf-8") as fh:
                        stored = json.load(fh)
                    if isinstance(stored, dict):
                        data.update(stored)
                except (OSError, ValueError):
                    pass
            _cache = data
            _cache_mtime = mtime
        return dict(_cache)


def save_settings(patch: dict) -> dict:
    global _cache, _cache_mtime
    with _lock:
        data = dict(_cache or load_settings())
        for key, value in patch.items():
            if key in DEFAULT_SETTINGS:
                data[key] = value
        data["firstRun"] = False
        _cache = data
        ensure_dirs()
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_PATH)
        try:
            _cache_mtime = os.path.getmtime(SETTINGS_PATH)
        except OSError:
            _cache_mtime = None
        return dict(data)
