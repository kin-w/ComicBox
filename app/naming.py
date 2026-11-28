"""命名识别规则。

规则来源（四项目交叉验证后的并集，未做裁剪）：
  * Kavita  Kavita.Services/Scanner/Parser.cs（Comic/Comic 系列名、卷、话正则集）
  * Komga   domain/service/FileSystemScanner.kt + ContentDetector（目录=系列、文件=单本、隐藏目录排除）
  * Mango   src/util/chapter_sort.cr / numeric_sort.cr（章节排序与页码自然排序）
  * Suwayomi eu.kanade.tachiyomi.util.chapter.ChapterRecognition（数字/小数/extra/omake 章节号）
"""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional

from . import config

# ---------------------------------------------------------------- 扩展名 ----

IMAGE_EXTS = {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".webp", ".gif", ".avif", ".bmp"}
ARCHIVE_EXTS = {".cbz", ".zip", ".cbr", ".rar", ".cb7", ".7z", ".7zip", ".cbt", ".tar", ".tar.gz", ".tgz"}
BOOK_EXTS = {".pdf", ".epub"}
# 写真套图里常混有短片：不参与阅读分页，只统计数量（目录大小一并计入）
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".webm", ".m4v", ".ts", ".rmvb", ".rm", ".mpg", ".mpeg", ".3gp"}
SUPPORTED_EXTS = IMAGE_EXTS | ARCHIVE_EXTS | BOOK_EXTS

LOOSE_LEAF = -100000.0   # Kavita: DefaultChapter / LooseLeafVolume

SKIP_DIR_NAMES = {
    "@eaDir", "__MACOSX", ".git", ".svn", "node_modules", "#recycle", "$RECYCLE.BIN",
    "System Volume Information", ".thumbnails", "lost+found", "@Recently-Snapshot",
}
SKIP_FILE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def is_image(name: str) -> bool:
    return ext_of(name) in IMAGE_EXTS


def is_video(name: str) -> bool:
    return ext_of(name) in VIDEO_EXTS


# ------------------------------------------------- 用户可配置规则读取 ----

_RULE_CACHE: dict[str, tuple[str, object]] = {}


def _rule_patterns(key: str) -> list[re.Pattern]:
    """设置中以换行分隔的正则列表；为空则回退到内置默认。"""
    raw = str(config.load_settings().get(key) or "").strip()
    if not raw:
        raw = str(config.DEFAULT_SETTINGS.get(key) or "")
    cached = _RULE_CACHE.get(key)
    if cached and cached[0] == raw:
        return cached[1]  # type: ignore[return-value]
    patterns: list[re.Pattern] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            patterns.append(re.compile(line, re.IGNORECASE))
        except re.error:
            continue
    _RULE_CACHE[key] = (raw, patterns)
    return patterns


def _rule_pattern(key: str, fallback: re.Pattern) -> re.Pattern:
    """设置中的单条正则；留空或非法时使用内置默认。"""
    raw = str(config.load_settings().get(key) or "").strip()
    if not raw:
        raw = str(config.DEFAULT_SETTINGS.get(key) or "").strip()
    cached = _RULE_CACHE.get(key)
    if cached and cached[0] == raw:
        return cached[1]  # type: ignore[return-value]
    rx = fallback
    if raw.strip():
        try:
            rx = re.compile(raw.strip(), re.IGNORECASE)
        except re.error:
            rx = fallback
    _RULE_CACHE[key] = (raw, rx)
    return rx


def is_archive(name: str) -> bool:
    return ext_of(name) in ARCHIVE_EXTS


def is_supported(name: str) -> bool:
    return ext_of(name) in SUPPORTED_EXTS


def ext_of(name: str) -> str:
    low = name.lower()
    for multi in (".tar.gz",):
        if low.endswith(multi):
            return multi
    return low[low.rfind("."):] if "." in low else ""


def should_skip(name: str) -> bool:
    """隐藏文件、macOS 附属文件、系统目录（Komga/Kavita 一致做法）。"""
    if not name:
        return True
    if name.startswith(".") or name.startswith("._") or name == "__MACOSX":
        return True
    if name in SKIP_FILE_NAMES or name in SKIP_DIR_NAMES:
        return True
    return False


# ------------------------------------------------------------ 自然排序 ----

_DIGITS = re.compile(r"(\d+)")


def natural_key(value: str):
    """Mango numeric_sort / Komga CaseInsensitiveSimpleNaturalComparator 等价实现。"""
    value = value.lower()
    parts = _DIGITS.split(value)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append((1, int(part), ""))
        else:
            out.append((0, 0, part))
    return out


# ------------------------------------------------------------- 标题清洗 ----

_EDITION_TAGS = re.compile(
    r"(?i)[\(\[\{]\s*(digital|scan|webrip|web-dl|cbr|cbz|complete|uncensored|"
    r"hd|hq|raw|translated|eng|chs|cht|zh|jpn|kr|汉化|中文|修图|嵌字|单行本|"
    r"全彩|完结|连载)\s*[\)\]\}]"
)
_EMPTY_SPACE = re.compile(r"\s{2,}")
_LEADING_NOISE = re.compile(r"^[\s\-_,.;:#\[\]()【】{}]+")
_TRAILING_NOISE = re.compile(r"[\s\-_,.;:#\[\]()【】{}]+$")


_END_TAG = re.compile(r"(?i)[\(\[（【]\s*(?:完|完结|완결)\s*[\)\]）】]")
_TRAILING_MARKER = re.compile(
    r"(?i)[\s\-_,·]*(?:"
    r"第\s*\d+(?:\.\d+)?\s*[卷册冊巻集话話回]"
    r"|\d+(?:\.\d+)?\s*[卷册冊巻集话話回화회권장]"
    r"|[卷册冊巻集]\s*\d+(?:\.\d+)?"
    r"|(?:vol(?:ume)?|v|tome|t)\.?\s*\d+(?:\.\d+)?"
    r"|(?:season|시즌)\s*\d+"
    r"|S\d+"
    r")$"
)


def _strip_trailing_markers(series: str) -> str:
    prev = None
    while prev != series:
        prev = series
        series = _TRAILING_MARKER.sub("", series).strip(" -_·,.")
    return series


def clean_title(title: str) -> str:
    """去下划线、版本标注、首尾分隔符，压缩空白（Kavita CleanTitle）。"""
    if not title:
        return ""
    title = title.replace("_", " ").replace("\u3000", " ")
    # 去掉开头的汉化组 / 字幕组方括号标识
    for _ in range(3):
        stripped = re.sub(r"^\s*(?:\[[^\]]*\]|【[^】]*】)\s*", "", title)
        if stripped == title:
            break
        title = stripped
    title = _END_TAG.sub(" ", title)
    title = _EDITION_TAGS.sub(" ", title)
    title = _EDITION_TAGS.sub(" ", title)
    title = _EMPTY_SPACE.sub(" ", title).strip()
    title = _LEADING_NOISE.sub("", title)
    title = _TRAILING_NOISE.sub("", title)
    return title.strip()


def normalize_for_match(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", text).strip().lower()


# ------------------------------------------------- 系列 / 卷 / 话 正则集 ----

def _rx(pattern: str, flags: int = 0) -> re.Pattern:
    return re.compile(pattern, flags)


# 系列名（Kavita 解析器核心子集 + 中文/日文/韩文规则）
JP_SERIES_PATTERNS = [
    r"^(?P<Series>.+?)\s*[·\-]?\s*第\s*\d+\s*[卷册冊巻集话話回]",
    r"^(?P<Series>.+?)\s*[卷册冊巻]\s*\d+",
    r"^(?P<Series>.+?)\s+\d+\s*[卷册冊巻集话話回화회권장]",
    r"^(?P<Series>.+?)[\s_]+S\d+[\s_]+\d+",
    r"^(?P<Series>.+?)[\s_]+(?:第\s*\d+\s*[卷册话話集]|레|話)",
    r"(?P<Series>.+?)(?:第\s*\d+\s*[卷册话話集]|레|話)",
    r"(?P<Series>.+?)[\s_\-]+(?:vol(?:ume)?\.?|tome|t)\s*\.?\s*\d+",
    r"(?P<Series>.+?)[\s_\-]+v(?:ol)?\.?\s*\d+",
    r"(?P<Series>.+?)[\s_\-]+(?:ch(?:apter|p)?\.?|c)\s*\.?\s*\d+",
    r"(?P<Series>.+?)\s*[-–]\s*(?:ch(?:apter|p)?\.?|c|issue|episode|ep\.?)\s*\.?\s*\d+",
    r"^(?P<Series>.+?)\s+(?:第\s*)?\d+(?:\.\d+)?\s*(?:话|話|回|권|巻|卷)",
    r"^(?P<Series>.+?)(?:\s|_)(?:Chapter|Ch\.|Episode|Ep\.?)\s*\d+",
    r"(?P<Series>.+?)\s*[(（]\s*(?:ch|ch\.|chapter|c)\s*\d+",
    r"^(?P<Series>.+?)\s+\d+(?:\.\d+)?\s*\(\d{4}\)",
    r"(?P<Series>.+?)\s+\(\d{4}[-–]\d{4}\)",
    r"^(?P<Series>(?!Vol).+?)\s+#?\d+(?:\.\d+)?(?:\s*[-–]\s*\d+)?$",
    r"(?P<Series>.+?)(?:\s|_)(?:SP|sp|sp\.)\s*\d+",
]

COMIC_SERIES_PATTERNS = [
    r"^(?P<Series>.+?)(?:\s|_)(?:v|vol|volume|t|tome)\.?\s*\d+",
    r"^(?P<Series>.+?)(?:\s|_)#\s*\d+",
    r"^(?P<Series>.+?)(?:\s|_)(?:c|ch|chapter|issue)\.?\s*#?\s*\d+",
    r"^(?P<Series>.+?)\s+\d+(?:\.\d+)?\s*\(\d{4}",
    r"^(?P<Series>.+?)\s*[(（]\d+\s+of\s+\d+",
    r"(?P<Series>.+?)\s+\(\d{4}\)",
] + JP_SERIES_PATTERNS

JP_VOLUME_PATTERNS = [
    r"(?:第\s*)(?P<Volume>\d+(?:\.\d+)?(?:[-–~]\d+(?:\.\d+)?)?)\s*(?:卷|册|冊|巻|集)",
    r"(?:卷|册|冊|巻)\s*(?P<Volume>\d+(?:\.\d+)?)",
    r"(?P<Volume>\d+(?:\.\d+)?)\s*(?:卷|册|冊|巻)",
    r"제?\s*(?P<Volume>\d+(?:\.\d+)?)\s*(?:권|장|巻)",
    r"(?:시즌|season)\s*(?P<Volume>\d+)",
    r"(?P<Volume>\d+)\s*(?:권|화|話)",
    r"(?:Том|том)\s*(?P<Volume>\d+(?:[-–]\d+)?)",
    r"(?P<Volume>\d+(?:[-–]\d+)?)\s*(?:Том|том)",
    r"(?:vol(?:ume)?|tome|t|v)\.?\s*[_\-\s]?(?P<Volume>\d+(?:\.\d+)?(?:[-–]\d+(?:\.\d+)?)?)",
    r"[\[\(（]\s*(?:volume|vol\.?)\s*(?P<Volume>\d+)\s*[\]\)）]",
    r"(?P<Volume>\d+)\s*巻",
]

COMIC_VOLUME_PATTERNS = [
    r"^(?P<Series>.+?)(?:\s|_)(?:t|v)(?P<Volume>\d+(?:\.\d+)?)",
    r"^(?P<Series>.+?)(?:\s|_)(?:v|vol|volume|tome|t)\.?\s*(?P<Volume>\d+)",
] + JP_VOLUME_PATTERNS

JP_CHAPTER_PATTERNS = [
    r"第\s*(?P<Chapter>\d+(?:\.\d+)?(?:[-–]\d+(?:\.\d+)?)?)\s*[话話回集章]",
    r"(?P<Chapter>\d+(?:\.\d+)?(?:[-–]\d+(?:\.\d+)?)?)\s*[话話回]",
    r"제?\s*(?P<Chapter>\d+(?:\.\d+)?)(?:-\d+)?\s*(?:화|회|話|话)",
    r"(?:Глава|глава|Главы)\s*\.?\s*(?P<Chapter>\d+(?:\.\d+)?)",
    r"(?:\b|_)(?:c|ch)(?:\.?\s?)(?P<Chapter>\d+(?:\.\d+)?(?:-c?\d+(?:\.\d+)?)?)",
    r"(?:Chapter|Ch\.|Chp\.?|Episode|Ep\.?)\s*\.?\s*(?P<Chapter>\d+(?:\.\d+)?(?:[-–]\d+(?:\.\d+)?)?)",
    r"(?:chapters?)\s*(?P<Chapter>\d+(?:\.\d+)?[-–]\d+(?:\.\d+)?)",
    r"(?:sp|SP|sp\.)\s*(?P<Chapter>\d+)",
    r"(?P<Chapter>\d+(?:\.\d+)?)\s*(?:of|\sof\s)\s*\d+",
    r"#\s*(?P<Chapter>\d+(?:\.\d+)?)",
]

COMIC_CHAPTER_PATTERNS = [
    r"(?:issue|iss)\s*#?\s*(?P<Chapter>\d+(?:\.\d+)?)",
    r"(?:\((?P<Chapter>\d+)\s+of\s+\d+)",
    r"^(?P<Series>.+?)(?:\s|_)#(?P<Chapter>\d+)",
    r"^(?P<Series>.+?)-\s*(?:chapter-)?(?P<Chapter>\d+)",
] + JP_CHAPTER_PATTERNS

_SPECIAL_MARKER = _rx(r"(?<![a-z])sp\s*(\d+)(?![a-z])", re.IGNORECASE)
_HAS_END = _rx(r"(\((완결?|完)\)|\[(완결?|完)\]|完结|完本|全本)")


def has_special_marker(name: str) -> bool:
    return bool(_SPECIAL_MARKER.search(name or ""))


def special_index(name: str) -> int:
    m = _SPECIAL_MARKER.search(name or "")
    return int(m.group(1)) if m else 0


def has_end_marker(name: str) -> bool:
    return bool(_HAS_END.search(name or ""))


def is_volume_folder(name: str) -> bool:
    cleaned = clean_title(name)
    if any(rx.match(cleaned) for rx in _rule_patterns("ruleVolumeFolders")):
        return True
    return any(rx.match(cleaned) for rx in _rule_patterns("ruleChapterFolders"))


# ------------------------------------------------------- 解析入口 ----------


def _first_group(patterns: list[str], text: str, group: str) -> Optional[str]:
    for pat in patterns:
        try:
            m = re.search(pat, text, re.IGNORECASE)
        except re.error:
            continue
        if m and m.groupdict().get(group):
            return m.group(group)
    return None


def parse_series_name(text: str, comic: bool = False) -> str:
    raw = _first_group(COMIC_SERIES_PATTERNS if comic else JP_SERIES_PATTERNS, text, "Series")
    if raw:
        cleaned = _strip_trailing_markers(clean_title(raw))
        if cleaned:
            return cleaned
    return ""


def parse_volume(text: str, comic: bool = False) -> Optional[str]:
    pats = COMIC_VOLUME_PATTERNS if comic else JP_VOLUME_PATTERNS
    value = _first_group(pats, text, "Volume")
    if value:
        return _normalize_range(value)
    m = re.search(r"[Ss](\d{1,3})(?!\d)", text)  # Tower of God S01
    if m and re.search(r"(?i)\b(season|s\d|\bS\d)", text):
        return _normalize_range(m.group(1))
    return None


def parse_chapter(text: str, comic: bool = False) -> Optional[str]:
    pats = COMIC_CHAPTER_PATTERNS if comic else JP_CHAPTER_PATTERNS
    value = _first_group(pats, text, "Chapter")
    if value:
        return _normalize_range(value)
    if has_special_marker(text):
        return None
    # Suwayomi ChapterRecognition 兜底：去掉卷标记与日期后的第一个数字
    stripped = _VOLUME_TOKEN.sub(" ", text)
    stripped = _DATE_TOKEN.sub(" ", stripped)
    stripped = _UNWANTED_NUM.sub(" ", stripped)
    m = re.search(r"(\d+(?:\.\d+)?)", stripped)
    if m:
        return _normalize_range(m.group(1))
    return None


_VOLUME_TOKEN = re.compile(r"第?\s*\d+(?:\.\d+)?\s*[卷册冊巻集]|[卷册冊巻]\s*\d+")
_DATE_TOKEN = re.compile(r"(?<!\d)(?:19|20)\d{2}[.\-/年]\d{1,2}(?:[.\-/月]\d{1,2})?(?!\d)")
_UNWANTED_NUM = re.compile(r"(?i)\b(?:v|ver|vol|volume|version|season|s|t)\s*\.?\s*\d+")


def chapter_decimal_bonus(text: str) -> float:
    """Suwayomi 规则：extra=0.99 / omake=0.98 / special=0.97，x.a -> x.1。"""
    low = (text or "").lower()
    if "extra" in low:
        return 0.99
    if "omake" in low:
        return 0.98
    if "special" in low:
        return 0.97
    m = re.search(r"\.([a-z])$", low)
    if m:
        n = ord(m.group(1)) - ord("a") + 1
        if n < 10:
            return n / 10
    return 0.0


def _normalize_range(value: str) -> str:
    value = value.replace("–", "-").replace("~", "-").replace("_", "-")
    value = re.sub(r"\s+", "", value)
    value = re.sub(r"-{2,}", "-", value)
    value = re.sub(r"(?i)^0+(?=\d)", "", value)
    parts = value.split("-", 1)
    if len(parts) == 2 and parts[1]:
        parts[0] = parts[0].lstrip("0") or "0"
        parts[1] = parts[1].lstrip("0") or "0"
        return f"{parts[0]}-{parts[1]}"
    return value.lstrip("0") or "0"


def numeric_value(value: Optional[str], default: float) -> float:
    if not value:
        return default
    try:
        first = value.split("-")[0]
        return float(first)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------ 写真套图 ----

# [XIUREN秀人网] 2018.01.19 No.0903 西希白兔[&陆萱萱]
_PHOTO_BRACKET = re.compile(r"^\s*(?:\[([^\]]+)\]|【([^】]+)】)")
_PHOTO_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})[.\-/年](\d{1,2})[.\-/月](\d{1,2})(?!\d)")
_PHOTO_NO = re.compile(r"(?i)(?<![a-z])no\.?\s*(\d{2,6})(?!\d)")
_PHOTO_MODEL_SPLIT = re.compile(r"\s*(?:&|＆|＋|\+|、|，|,|/|／)\s*")
_PHOTO_TAIL_TAGS = re.compile(
    r"(?i)\b(?:photo|photoset|gravure|digital|hd|raw|set)\b|写真|套图|高清|原图|无修"
)
# 新式写真命名：模特A&模特B 名称 [68P-113MB] / [2V]（无站点方括号、无 No 编号、无日期）
# 尾部数量/大小标签：[68P] [68P-113MB] [2V] [1V-89P] [89P-2V] 等（P=图片数 V=视频数 MB/GB=大小）
_PHOTO_ANY_TAG = re.compile(
    r"[\[(（]\s*\d+\s*[pPvV](?:\s*[-–~—]\s*\d+\s*(?:[pPvV]|[mM][bB]|[gG][bB]))?\s*[\]）)]"
)


@dataclass
class PhotoSet:
    """写真套图的命名信息：站点 / 发布日期 / 编号 / 出镜人物。"""

    studio: str = ""
    date: str = ""
    number: str = ""
    name: str = ""
    models: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        if self.number:
            return "No." + self.number
        return self.name or ""

    @property
    def series(self) -> str:
        return " & ".join(self.models)


def parse_photo(stem: str) -> Optional[PhotoSet]:
    """识别写真目录命名，支持两类格式：

    1. 传统格式 ``[站点] 日期 No.编号 出镜人物``（如 ``[XIUREN秀人网] 2018.01.19 No.0903 西希白兔``）。
    2. 新式格式 ``模特A&模特B&模特C 名称 [68P-113MB]``：
       模特名用 ``&`` 分隔（``_`` 是名字一部分），尾部 ``[68P-113MB]`` / ``[2V]`` 是
       图片数量 / 视频数量 / 文件大小标签，不计入名称。
    两种格式可混用（如 ``[XiuRen秀人网] 2020.02.21 No.1997 陆萱萱&陶喜乐_lele 模特合集 [68P-113MB]``）。
    """
    if not stem:
        return None
    no_rx = _rule_pattern("rulePhotoNo", _PHOTO_NO)
    date_rx = _rule_pattern("rulePhotoDate", _PHOTO_DATE)
    studio_rx = _rule_pattern("rulePhotoStudio", _PHOTO_BRACKET)
    split_rx = _rule_pattern("rulePhotoSplit", _PHOTO_MODEL_SPLIT)
    tag_rx = _rule_pattern("rulePhotoTags", _PHOTO_TAIL_TAGS)
    no = no_rx.search(stem)
    date_m = date_rx.search(stem)
    bracket = studio_rx.match(stem)

    # 特征判定：传统格式需编号 + (日期或站点)；新式格式需 & 多模特 + 数量标签
    has_traditional = bool(no) and bool(date_m or bracket)
    has_amp = ("&" in stem or "＆" in stem) and bool(_PHOTO_ANY_TAG.search(stem))
    if not has_traditional and not has_amp:
        return None

    photo = PhotoSet()
    if bracket:
        photo.studio = (bracket.group(1) or bracket.group(2) or "").strip()
    if no:
        photo.number = no.group(1)
    if date_m:
        year, month, day = date_m.group(1), int(date_m.group(2)), int(date_m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            photo.date = "%s-%02d-%02d" % (year, month, day)

    # 主体：剥掉站点/日期/编号/文字标签/数量标签后，剩余即「模特名 & 名称」
    rest = stem[bracket.end():] if bracket else stem
    rest = date_rx.sub(" ", rest)
    rest = no_rx.sub(" ", rest)
    rest = tag_rx.sub(" ", rest)
    rest = _PHOTO_ANY_TAG.sub(" ", rest)
    # 残留括号（合作标记 [&陆萱萱] / (与陆萱萱)）剥离
    rest = re.sub(r"[\[\]()（）【】]", " ", rest)
    rest = _EMPTY_SPACE.sub(" ", rest).strip()

    if "&" in rest or "＆" in rest:
        # 多模特：按 & 分割；每段第一个空白前的词为模特名（_ 保留），空白后为名称
        segments = [s.strip() for s in split_rx.split(rest) if s.strip()]
        models: list[str] = []
        name_parts: list[str] = []
        for seg in segments:
            if " " in seg or "\u3000" in seg:
                head, _, tail = seg.partition(" " if " " in seg else "\u3000")
                if head:
                    models.append(head)
                if tail.strip():
                    name_parts.append(tail.strip())
            else:
                models.append(seg)
        photo.models = _dedup(models)
        if name_parts:
            photo.name = clean_title(" ".join(name_parts))
    else:
        # 单模特（无 &）：整段即模特名，去除名称标签后按模特名处理
        photo.models = _dedup([m.strip() for m in split_rx.split(rest) if m.strip()])
        if not photo.models and photo.studio:
            photo.models = [photo.studio]
    if not photo.models:
        return None
    return photo


def _dedup(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


# ------------------------------------------------------------ 书名解析 ----


@dataclass
class ParsedName:
    series: str = ""
    volume: Optional[str] = None
    chapter: Optional[str] = None
    title: str = ""
    is_special: bool = False
    special_no: int = 0
    volume_sort: float = LOOSE_LEAF
    chapter_sort: float = LOOSE_LEAF
    has_end_marker: bool = False
    photo: Optional[PhotoSet] = None


def parse_filename(stem: str, comic: bool = False, photo: bool = False) -> ParsedName:
    info = ParsedName()
    photo_set = parse_photo(stem) if photo else None
    if photo_set is not None:
        # 写真套图：系列=出镜人物，章节=编号（保留前导零用于展示）
        info.photo = photo_set
        info.series = photo_set.series
        info.title = photo_set.title or clean_title(stem)
        info.chapter = photo_set.number or None
        info.chapter_sort = numeric_value(photo_set.number, LOOSE_LEAF)
        return info
    info.title = clean_title(stem)
    info.series = parse_series_name(stem, comic)
    info.volume = parse_volume(stem, comic)
    info.chapter = parse_chapter(stem, comic)
    info.has_end_marker = has_end_marker(stem)
    if has_special_marker(stem):
        info.is_special = True
        info.special_no = special_index(stem)
        info.volume = None
        info.chapter = None
    info.volume_sort = numeric_value(info.volume, LOOSE_LEAF)
    info.chapter_sort = numeric_value(info.chapter, LOOSE_LEAF)
    if info.chapter and info.chapter_sort != LOOSE_LEAF:
        info.chapter_sort += chapter_decimal_bonus(stem)
    return info


# ------------------------------------------------------------ 封面识别 ----

_COVER_NAME = re.compile(
    r"(?i)^(?:!?cover|folder|poster|front|cover[-_ ]?\d*|封面)(?:\.[a-z0-9]+)?$"
)


def is_cover_name(name: str) -> bool:
    raw = str(config.load_settings().get("ruleCoverNames") or "")
    names = [n.strip().lower() for n in re.split(r"[,，\n]", raw) if n.strip()]
    if not names:
        return bool(_COVER_NAME.match(name.strip()))
    low = name.strip().lower().lstrip("!")
    base = re.sub(r"\.[a-z0-9]+$", "", low)
    for word in names:
        if base == word:
            return True
        if base.startswith(word):
            tail = base[len(word):].strip("_- .")
            if not tail or tail.isdigit():
                return True
    return False


# ------------------------------------------------------- ComicInfo.xml ----


@dataclass
class ComicInfo:
    series: str = ""
    title: str = ""
    number: str = ""
    volume: str = ""
    summary: str = ""
    writer: str = ""
    penciller: str = ""
    genre: str = ""
    year: str = ""
    count: str = ""
    language: str = ""
    publisher: str = ""
    page_count: str = ""
    extra: dict = field(default_factory=dict)


def parse_comicinfo(raw: bytes) -> Optional[ComicInfo]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    ci = ComicInfo()

    def pick(tag: str) -> str:
        node = root.find(tag)
        return (node.text or "").strip() if node is not None and node.text else ""

    ci.series = pick("Series")
    ci.title = pick("Title")
    ci.number = pick("Number")
    ci.volume = pick("Volume")
    ci.summary = pick("Summary")
    ci.writer = pick("Writer")
    ci.penciller = pick("Penciller")
    ci.genre = pick("Genre")
    ci.year = pick("Year")
    ci.count = pick("Count")
    ci.language = pick("LanguageISO")
    ci.publisher = pick("Publisher")
    ci.page_count = pick("PageCount")
    return ci
