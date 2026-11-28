"""格式解析层：把“一本书”抽象成有序页面流。

覆盖四种参考实现的并集：
  cbz/zip、cbr/rar(v4/v5)、cb7/7z、cbt/tar(.gz)、pdf、epub、纯图片目录、单张图片。
新增格式只需实现 BookSource 并注册到 open_book()。
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from . import config, naming

try:
    import py7zr  # type: ignore
except Exception:  # pragma: no cover
    py7zr = None

try:
    import pypdfium2 as pdfium  # type: ignore
except Exception:  # pragma: no cover
    pdfium = None

try:
    from PIL import Image, ImageOps  # type: ignore
except Exception:  # pragma: no cover
    Image = ImageOps = None


class UnsupportedFormat(Exception):
    pass


@dataclass
class Page:
    index: int
    name: str


class BookSource(ABC):
    """一本书的页面读取接口。"""

    format = "unknown"

    def __init__(self, path: str):
        self.path = path
        self._pages: Optional[list[str]] = None

    def pages(self) -> list[Page]:
        if self._pages is None:
            self._pages = self._list()
        return [Page(i, n) for i, n in enumerate(self._pages)]

    @abstractmethod
    def _list(self) -> list[str]: ...

    @abstractmethod
    def read(self, index: int, width: int = 0) -> bytes: ...

    def close(self) -> None:  # 默认无资源
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _filter_entries(names: list[str]) -> list[str]:
    out = []
    for name in names:
        base = name.rsplit("/", 1)[-1]
        if not base or name.endswith("/"):
            continue
        if "__MACOSX" in name or base.startswith("._") or naming.should_skip(base):
            continue
        if not naming.is_image(base):
            continue
        out.append(name)
    out.sort(key=naming.natural_key)
    return out


class ZipSource(BookSource):
    format = "zip"

    def __init__(self, path: str):
        super().__init__(path)
        self._zf = zipfile.ZipFile(path)

    def _list(self) -> list[str]:
        return _filter_entries([i.filename for i in self._zf.infolist() if not i.is_dir()])

    def read(self, index: int, width: int = 0) -> bytes:
        name = self.pages()[index].name
        return self._zf.read(name)

    def close(self) -> None:
        self._zf.close()


class TarSource(BookSource):
    format = "tar"

    def __init__(self, path: str):
        super().__init__(path)
        self._tf = tarfile.open(path, "r:*")

    def _list(self) -> list[str]:
        return _filter_entries([m.name for m in self._tf.getmembers() if m.isfile()])

    def read(self, index: int, width: int = 0) -> bytes:
        name = self.pages()[index].name
        fh = self._tf.extractfile(name)
        if fh is None:
            raise UnsupportedFormat(f"无法读取 {name}")
        return fh.read()

    def close(self) -> None:
        self._tf.close()


class RarSource(BookSource):
    """通过 bsdtar(libarchive) 读取 rar/rar5，无需额外 Python 依赖。"""

    format = "rar"

    def __init__(self, path: str):
        super().__init__(path)
        self._bsdtar = shutil.which("bsdtar") or shutil.which("tar")

    @classmethod
    def available(cls) -> bool:
        return bool(shutil.which("bsdtar") or shutil.which("tar"))

    def _run(self, args: list[str]) -> bytes:
        if not self._bsdtar:
            raise UnsupportedFormat("缺少 bsdtar，无法读取 RAR")
        proc = subprocess.run(
            [self._bsdtar, *args], capture_output=True, timeout=180
        )
        if proc.returncode != 0:
            raise UnsupportedFormat(proc.stderr.decode("utf-8", "ignore")[:200])
        return proc.stdout

    def all_names(self) -> list[str]:
        raw = self._run(["-tf", self.path]).decode("utf-8", "ignore")
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def _list(self) -> list[str]:
        return _filter_entries(self.all_names())

    def read(self, index: int, width: int = 0) -> bytes:
        name = self.pages()[index].name
        return self._run(["-xOf", self.path, name])


class SevenZipSource(BookSource):
    """py7zr 解压到缓存目录后读取（兼容 0.x / 1.x 不同 API）。"""

    format = "7z"

    def __init__(self, path: str):
        super().__init__(path)
        if py7zr is None:
            raise UnsupportedFormat("缺少 py7zr，无法读取 7z")
        try:
            stamp = f"{os.path.getmtime(path)}:{os.path.getsize(path)}"
        except OSError:
            stamp = "0"
        key = hashlib.sha1(f"{path}|{stamp}".encode("utf-8")).hexdigest()[:16]
        self._dir = os.path.join(config.CACHE_DIR, "7z", key)

    def all_names(self) -> list[str]:
        with py7zr.SevenZipFile(self.path, "r") as zf:
            return zf.getnames()

    def _list(self) -> list[str]:
        return _filter_entries(self.all_names())

    def _safe_target(self, name: str) -> str:
        parts = [p for p in name.replace("\\", "/").split("/") if p and p not in (".", "..")]
        return os.path.join(self._dir, *parts)

    def _ensure(self, name: str) -> str:
        target = self._safe_target(name)
        if os.path.isfile(target):
            return target
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with py7zr.SevenZipFile(self.path, "r") as zf:
            zf.extract(path=self._dir, targets=[name])
        if not os.path.isfile(target):
            raise UnsupportedFormat(f"7z 条目解压失败: {name}")
        return target

    def read(self, index: int, width: int = 0) -> bytes:
        with open(self._ensure(self.pages()[index].name), "rb") as fh:
            return fh.read()

    def read_entry(self, name: str) -> bytes:
        with open(self._ensure(name), "rb") as fh:
            return fh.read()


class FolderSource(BookSource):
    format = "folder"

    def _list(self) -> list[str]:
        names = []
        for entry in os.scandir(self.path):
            if not entry.is_file() or not naming.is_image(entry.name) or naming.should_skip(entry.name):
                continue
            # cover.jpg 等侧边封面文件不作为正文页面，与扫描统计保持一致
            if naming.is_cover_name(entry.name):
                continue
            names.append(entry.name)
        names.sort(key=naming.natural_key)
        return names

    def read(self, index: int, width: int = 0) -> bytes:
        with open(os.path.join(self.path, self.pages()[index].name), "rb") as fh:
            return fh.read()


class SingleImageSource(BookSource):
    format = "image"

    def _list(self) -> list[str]:
        return [os.path.basename(self.path)]

    def read(self, index: int, width: int = 0) -> bytes:
        with open(self.path, "rb") as fh:
            return fh.read()


class PdfSource(BookSource):
    format = "pdf"

    def __init__(self, path: str):
        super().__init__(path)
        if pdfium is None:
            raise UnsupportedFormat("缺少 pypdfium2，无法读取 PDF")
        self._doc = pdfium.PdfDocument(path)

    def _list(self) -> list[str]:
        return [f"page-{i + 1:04d}" for i in range(len(self._doc))]

    def read(self, index: int, width: int = 0) -> bytes:
        page = self._doc[index]
        target = width or 1600
        base_width = page.get_width() or target
        scale = max(0.5, min(4.0, target / base_width))
        bitmap = page.render(scale=scale)
        pil = bitmap.to_pil()
        out = io.BytesIO()
        pil.convert("RGB").save(out, format="JPEG", quality=86)
        return out.getvalue()

    def close(self) -> None:
        try:
            self._doc.close()
        except Exception:
            pass


_EPUB_IMG = re.compile(rb"(?:src|href)\s*=\s*[\"']([^\"']+\.(?:jpe?g|png|webp|gif|avif|bmp))[\"']", re.I)
_EPUB_META = re.compile(rb"<dc:(title|creator)[^>]*>(.*?)</dc:\1>", re.I | re.S)


class EpubSource(BookSource):
    """EPUB：优先按 spine 顺序提取图片，退化为按自然排序提取全部图片。"""

    format = "epub"

    def __init__(self, path: str):
        super().__init__(path)
        self._zf = zipfile.ZipFile(path)
        self.metadata = self._read_metadata()

    def _read_metadata(self) -> dict:
        meta: dict = {}
        try:
            container = self._zf.read("META-INF/container.xml").decode("utf-8", "ignore")
            m = re.search(r'full-path="([^"]+\.opf)"', container)
            if m:
                opf = self._zf.read(m.group(1)).decode("utf-8", "ignore")
                for key, value in _EPUB_META.findall(opf.encode()):
                    label = "title" if key.lower() == b"title" else "author"
                    meta[label] = re.sub(r"<[^>]+>", "", value.decode("utf-8", "ignore")).strip()
        except Exception:
            pass
        return meta

    def _list(self) -> list[str]:
        image_names = [n for n in self._zf.namelist() if naming.is_image(n)]
        ordered: list[str] = []
        try:
            container = self._zf.read("META-INF/container.xml").decode("utf-8", "ignore")
            m = re.search(r'full-path="([^"]+\.opf)"', container)
            if m:
                opf_path = m.group(1)
                base = opf_path.rsplit("/", 1)[0] if "/" in opf_path else ""
                opf = self._zf.read(opf_path).decode("utf-8", "ignore")
                spine = re.search(r"<spine[^>]*>(.*?)</spine>", opf, re.S)
                manifest = dict(
                    (mid, href)
                    for mid, href in re.findall(r'<item[^>]*id="([^"]+)"[^>]*href="([^"]+)"', opf)
                )
                if spine:
                    for idref in re.findall(r'idref="([^"]+)"', spine.group(1)):
                        href = manifest.get(idref)
                        if not href:
                            continue
                        target = (base + "/" + href if base else href).replace("//", "/")
                        try:
                            html = self._zf.read(target)
                        except KeyError:
                            continue
                        for rel in _EPUB_IMG.findall(html):
                            rel_s = rel.decode("utf-8", "ignore").split("?")[0]
                            resolved = _join_rel(target, rel_s)
                            if resolved in image_names and resolved not in ordered:
                                ordered.append(resolved)
        except Exception:
            ordered = []
        if not ordered:
            return _filter_entries(image_names)
        rest = [n for n in _filter_entries(image_names) if n not in ordered]
        return ordered + rest

    def read(self, index: int, width: int = 0) -> bytes:
        return self._zf.read(self.pages()[index].name)

    def close(self) -> None:
        self._zf.close()


def _join_rel(base_file: str, rel: str) -> str:
    base_dir = base_file.rsplit("/", 1)[0] if "/" in base_file else ""
    parts = (base_dir.split("/") if base_dir else [])
    for token in rel.replace("\\", "/").split("/"):
        if token in ("", "."):
            continue
        if token == "..":
            if parts:
                parts.pop()
        else:
            parts.append(token)
    return "/".join(parts)


# ------------------------------------------------------------ 工厂 ----------

_EXT_SOURCE = {
    ".cbz": ZipSource, ".zip": ZipSource,
    ".cbr": RarSource, ".rar": RarSource,
    ".cb7": SevenZipSource, ".7z": SevenZipSource, ".7zip": SevenZipSource,
    ".cbt": TarSource, ".tar": TarSource, ".tar.gz": TarSource, ".tgz": TarSource,
    ".pdf": PdfSource,
    ".epub": EpubSource,
}


def sniff(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
    except OSError:
        return None
    if head.startswith(b"PK"):
        return "zip"
    if head.startswith(b"Rar!"):
        return "rar"
    if head.startswith(b"7z"):
        return "7z"
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x1f\x8b"):
        return "tar"
    return None


def detect_format(path: str) -> str:
    if os.path.isdir(path):
        return "folder"
    ext = naming.ext_of(path)
    if ext in _EXT_SOURCE:
        return _EXT_SOURCE[ext].format
    if ext in naming.IMAGE_EXTS:
        return "image"
    return sniff(path) or "unknown"


def open_book(path: str) -> BookSource:
    if os.path.isdir(path):
        return FolderSource(path)
    ext = naming.ext_of(path)
    cls = _EXT_SOURCE.get(ext)
    if cls is None:
        if ext in naming.IMAGE_EXTS:
            return SingleImageSource(path)
        kind = sniff(path)
        cls = {"zip": ZipSource, "rar": RarSource, "7z": SevenZipSource}.get(kind or "")
        if cls is None:
            raise UnsupportedFormat(f"不支持的格式: {ext or path}")
    if cls is RarSource and not RarSource.available():
        alt = {"zip": ZipSource, "7z": SevenZipSource, "tar": TarSource, "pdf": PdfSource}.get(sniff(path) or "")
        if alt is None:
            raise UnsupportedFormat("缺少 bsdtar，无法读取 RAR")
        return alt(path)
    try:
        return cls(path)
    except UnsupportedFormat:
        # 扩展名与实际容器不符时的兜底（例如 .cbr 实为 zip）
        alt = {"zip": ZipSource, "7z": SevenZipSource, "tar": TarSource, "pdf": PdfSource}.get(sniff(path) or "")
        if alt is not None and alt is not cls:
            return alt(path)
        raise


# ------------------------------------------------------------ 图片处理 -----


def to_jpeg(data: bytes, width: int = 0, quality: int = 88) -> bytes:
    if Image is None:
        return data
    try:
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if width and im.width > width:
                ratio = width / im.width
                im = im.resize((width, max(1, int(im.height * ratio))), Image.LANCZOS)
            if im.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", im.size, (255, 255, 255))
                conv = im.convert("RGBA")
                background.paste(conv, mask=conv.split()[-1])
                im = background
            elif im.mode != "RGB":
                im = im.convert("RGB")
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=quality, optimize=True, progressive=True)
            return out.getvalue()
    except Exception:
        return data


def make_cover(data: bytes, width: int = 480, quality: int = 84) -> bytes:
    return to_jpeg(data, width=width, quality=quality)


# ------------------------------------------------------------ 禁漫天堂 scramble ----
# 禁漫天堂（18comic/JMComic）把图片按水平条切分后打乱，防止直接下载。
# 依据 album id 与图片文件名计算切分数，再按逆序重组还原原图。
# 算法来自 JMComic-Crawler-Python 的公开反编译实现。

SCRAMBLE_220980 = 220980   # 低于此 album id：不打乱
SCRAMBLE_268850 = 268850   # 220980~268849：固定 10 段
SCRAMBLE_421926 = 421926   # 268850~421925：MD5 取模 x=10；421926+：x=8


def _jm_segment_count(aid: int, filename: str) -> int:
    """计算图片被切成的段数；0 表示未打乱。"""
    try:
        aid = int(aid)
    except (TypeError, ValueError):
        return 0
    if aid < SCRAMBLE_220980:
        return 0
    if aid < SCRAMBLE_268850:
        return 10
    x = 10 if aid < SCRAMBLE_421926 else 8
    digest = hashlib.md5(f"{aid}{filename}".encode()).hexdigest()
    num = ord(digest[-1]) % x
    return num * 2 + 2


def descramble_photo(data: bytes, aid: int, filename: str) -> bytes:
    """还原禁漫天堂打乱后的图片；无法解析时原样返回。

    aid       : 相册/本子 id（从图片 URL 的 /media/photos/{photo_id}/ 取得）
    filename  : 图片文件名（如 00001.webp；内部会去掉扩展名参与 MD5，与官方一致）
    """
    if Image is None:
        return data
    # 官方算法里 filename 不含扩展名（img_file_name 截取到最后一个 . 之前）
    bare = str(filename or "")
    if "." in bare:
        bare = bare.rsplit(".", 1)[0]
    num = _jm_segment_count(aid, bare)
    if num <= 1:
        return data
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            w, h = im.size
            if h <= 1:
                return data
            result = Image.new(im.mode, (w, h))
            over = h % num
            move = h // num
            for i in range(num):
                y_src = h - move * (i + 1) - over
                height = move + (over if i == 0 else 0)
                y_dst = move * i + (0 if i == 0 else over)
                strip = im.crop((0, y_src, w, y_src + height))
                result.paste(strip, (0, y_dst, w, y_dst + height))
            out = io.BytesIO()
            result.save(out, format=im.format or "JPEG")
            return out.getvalue()
    except Exception:
        return data


def thumbnail_bytes(data: bytes, width: int = 300) -> bytes:
    return to_jpeg(data, width=width, quality=78)


# ------------------------------------------------------------ 元数据 -------


def read_comicinfo(path: str) -> Optional[naming.ComicInfo]:
    """从压缩包 / 目录里读取 ComicInfo.xml（Komga、Kavita、Suwayomi 通用）。"""
    try:
        if os.path.isdir(path):
            candidate = os.path.join(path, "ComicInfo.xml")
            if os.path.isfile(candidate):
                with open(candidate, "rb") as fh:
                    return naming.parse_comicinfo(fh.read())
            return None
        src = open_book(path)
        try:
            if isinstance(src, ZipSource):
                for name in src._zf.namelist():
                    if name.rsplit("/", 1)[-1].lower() == "comicinfo.xml":
                        return naming.parse_comicinfo(src._zf.read(name))
            elif isinstance(src, TarSource):
                for member in src._tf.getmembers():
                    if member.name.rsplit("/", 1)[-1].lower() == "comicinfo.xml":
                        fh = src._tf.extractfile(member)
                        if fh:
                            return naming.parse_comicinfo(fh.read())
            elif isinstance(src, (RarSource, SevenZipSource)):
                for name in src.all_names():
                    if name.rsplit("/", 1)[-1].lower() == "comicinfo.xml":
                        if isinstance(src, SevenZipSource):
                            return naming.parse_comicinfo(src.read_entry(name))
                        return naming.parse_comicinfo(src._run(["-xOf", path, name]))
                return None
            elif isinstance(src, EpubSource):
                return None
        finally:
            src.close()
    except Exception:
        return None
    return None
