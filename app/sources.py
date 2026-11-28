"""标准化文件路径访问层（扩展点）。

所有文件读取都必须经过 PathProvider，不允许业务代码直接拼 os.path。
以后接入 WebDAV / SMB / 网盘时，只需实现同样的接口并注册，扫描、解析、
阅读器无需改动。
"""
from __future__ import annotations

import io
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import BinaryIO, Iterable


class PathAccessError(Exception):
    """路径不可访问 / 越界。"""


@dataclass
class DirEntryInfo:
    name: str
    path: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0


class PathProvider(ABC):
    """路径提供者接口（标准化扩展契约）。

    约定 path 一律使用“虚拟路径”字符串，由 provider 负责映射到真实存储。
    LocalProvider 中虚拟路径即绝对路径。
    """

    scheme: str = "local"

    @abstractmethod
    def resolve(self, path: str) -> str:
        """校验并归一化路径，越界抛 PathAccessError。"""

    @abstractmethod
    def exists(self, path: str) -> bool: ...

    @abstractmethod
    def is_dir(self, path: str) -> bool: ...

    @abstractmethod
    def stat(self, path: str) -> DirEntryInfo: ...

    @abstractmethod
    def listdir(self, path: str) -> list[DirEntryInfo]: ...

    @abstractmethod
    def open(self, path: str) -> BinaryIO:
        """以只读二进制流打开文件。"""


class LocalPathProvider(PathProvider):
    """本地磁盘实现：允许访问服务器上任意可读目录（Docker 中受挂载范围限制）。"""

    scheme = "local"

    def __init__(self, roots: Iterable[str]):
        self.roots = [os.path.abspath(r) for r in roots if r]

    # ---- 接口 ----
    def resolve(self, path: str) -> str:
        if not path:
            raise PathAccessError("路径为空")
        return os.path.realpath(os.path.abspath(path))

    def exists(self, path: str) -> bool:
        try:
            return os.path.exists(self.resolve(path))
        except PathAccessError:
            return False

    def is_dir(self, path: str) -> bool:
        return os.path.isdir(self.resolve(path))

    def stat(self, path: str) -> DirEntryInfo:
        real = self.resolve(path)
        st = os.stat(real)
        return DirEntryInfo(os.path.basename(real), real, os.path.isdir(real), st.st_size, st.st_mtime)

    def listdir(self, path: str) -> list[DirEntryInfo]:
        real = self.resolve(path)
        out: list[DirEntryInfo] = []
        try:
            with os.scandir(real) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        out.append(
                            DirEntryInfo(
                                entry.name,
                                entry.path,
                                entry.is_dir(follow_symlinks=False),
                                st.st_size,
                                st.st_mtime,
                            )
                        )
                    except OSError:
                        continue
        except OSError as exc:
            raise PathAccessError(str(exc)) from exc
        return out

    def open(self, path: str) -> BinaryIO:
        return open(self.resolve(path), "rb", buffering=io.DEFAULT_BUFFER_SIZE)


class ProviderRegistry:
    """路径提供者注册表：scheme -> factory。

    新增数据源（WebDAV、SMB、对象存储）时：
        registry.register("webdav", lambda cfg: WebDavProvider(cfg))
    之后所有 API 只需传 "webdav://path" 即可无缝接入。
    """

    def __init__(self) -> None:
        self._factories = {}
        self._instances: dict[str, PathProvider] = {}

    def register(self, scheme: str, factory) -> None:
        self._factories[scheme] = factory

    def get(self, scheme: str = "local") -> PathProvider:
        if scheme in self._instances:
            return self._instances[scheme]
        factory = self._factories.get(scheme)
        if factory is None:
            raise PathAccessError(f"未知的路径提供者: {scheme}")
        inst = factory()
        self._instances[scheme] = inst
        return inst

    def reset(self) -> None:
        self._instances.clear()


registry = ProviderRegistry()
