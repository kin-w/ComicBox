"""界面语言包：和 rules 规则源一样，直接读取 language 文件夹里的 *.json。

查找顺序：data/language/（可选，放进来可覆盖同名语言或新增语言）→ 项目内 language/（随版本发布，
内置简体中文 / 繁體中文（台灣） / 繁體中文（香港） / English / 日本語 / 한국어 / Русский / Deutsch / Français）。
文件格式：

    {
      "code": "en",              # 语言代码，同时是文件名
      "label": "English",        # 语言下拉里显示的名字，用该语言自身书写
      "htmlLang": "en",          # 写到 <html lang> 上的值
      "order": 3,                # 排序，越小越靠前
      "strings": { "首页": "Home", ... },
      "rules": [["^共 (.+) 个系列$", "$1 series"], ...]
    }

词典以简体中文原文为键；rules 是带变量的句子（正则 → 替换串，$1 引用捕获组）。
简体中文是内置的默认语言：strings 留空即可，界面直接显示源码中的中文。
"""
from __future__ import annotations

import json
import os
import threading

from . import config

LANG_DIRS = [
    os.path.join(config.DATA_DIR, "language"),
    os.path.join(config.BASE_DIR, "language"),
]

DEFAULT_CODE = "zh-CN"

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict]] = {}


def _candidates() -> dict[str, list[str]]:
    """语言代码 → 候选文件（优先级从高到低），后面的目录只能新增不能覆盖同名的。"""
    out: dict[str, list[str]] = {}
    for folder in LANG_DIRS:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith(".json"):
                continue
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            code = os.path.splitext(name)[0]
            out.setdefault(code, []).append(path)
    return out


def _int(value, fallback: int = 99) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _read(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    strings = raw.get("strings")
    if not isinstance(strings, dict):
        strings = {}
    rules: list[list[str]] = []
    for item in raw.get("rules") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            rules.append([str(item[0]), str(item[1])])
    code = str(raw.get("code") or os.path.splitext(os.path.basename(path))[0])
    return {
        "code": code,
        "label": str(raw.get("label") or code),
        "htmlLang": str(raw.get("htmlLang") or code),
        "order": _int(raw.get("order")),
        "strings": {str(k): str(v) for k, v in strings.items() if str(k)},
        "rules": rules,
    }


def _load(code: str) -> dict | None:
    """读取语言包：以项目内置的 language/ 为底，data/language/ 的同名文件覆盖。

    分成两层而不是「有 data 就整份替换」，这样用户只改了几句译文时，
    内置包后续新增的词条依然能生效，不会因为一份旧副本而缺失。
    """
    paths = _candidates().get(code)
    if not paths:
        return None
    try:
        stamps = tuple(os.path.getmtime(p) for p in paths)
    except OSError:
        return None
    with _lock:
        hit = _cache.get(code)
        if hit and hit[0] == (stamps, tuple(paths)):
            return hit[1]
    layers: list[tuple[str, dict]] = []
    for path in reversed(paths):  # 内置在前，data 里的副本在后覆盖
        data = _read(path)
        if data is not None:
            layers.append((path, data))
    if not layers:
        return None
    path, data = layers[0]
    if len(layers) > 1:
        merged = dict(data)
        strings = dict(data.get("strings") or {})
        for extra_path, upper in layers[1:]:
            strings.update(upper.get("strings") or {})
            if upper.get("rules"):
                merged["rules"] = upper["rules"]
            merged["label"] = upper["label"]
            merged["htmlLang"] = upper["htmlLang"]
            merged["order"] = upper["order"]
            merged["_path"] = extra_path
        merged["strings"] = strings
        merged["_local"] = True
        data = merged
    with _lock:
        _cache[code] = ((stamps, tuple(paths)), data)
    return data


def export_local(code: str) -> dict:
    """把内置语言包复制一份到 data/language，方便用户直接改译文。

    已存在则不覆盖（避免冲掉用户的修改）；返回 exported 表示本次是否真的写了文件。
    """
    code = str(code or "").strip()
    builtin = os.path.join(config.BASE_DIR, "language", code + ".json")
    target = os.path.join(config.DATA_DIR, "language", code + ".json")
    if not code or not os.path.isfile(builtin):
        return {"exported": False, "path": "", "reason": "builtin-missing"}
    if os.path.isfile(target):
        return {"exported": False, "path": target, "reason": "exists"}
    try:
        with open(builtin, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {"exported": False, "path": "", "reason": "read-failed"}
    if isinstance(raw, dict):
        raw["_note"] = (
            "本文件从项目内置 language/" + code + ".json 复制而来，放在 data/language/ 下可覆盖内置译文；"
            "只需要保留想修改的词条即可，其余会自动沿用内置版本。删除本文件即恢复内置版本。"
        )
    try:
        os.makedirs(os.path.join(config.DATA_DIR, "language"), exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    except OSError:
        return {"exported": False, "path": "", "reason": "write-failed"}
    return {"exported": True, "path": target, "reason": "copied"}


def languages() -> list[dict]:
    """可用语言列表，简体中文始终排在最前（缺文件时也会兜底显示）。"""
    found = []
    for code in _candidates():
        data = _load(code)
        if data is None:
            continue
        found.append({
            "code": data["code"],
            "label": data["label"],
            "htmlLang": data["htmlLang"],
            "order": data["order"],
        })
    found.sort(key=lambda item: (item["code"] != DEFAULT_CODE, item["order"], item["code"]))
    if not any(item["code"] == DEFAULT_CODE for item in found):
        found.insert(0, {"code": DEFAULT_CODE, "label": "简体中文", "htmlLang": "zh-CN", "order": 0})
    return found


def pack(code: str) -> dict | None:
    """单个语言包的完整内容（strings + rules），供前端一次性加载。"""
    data = _load(code)
    if data is None:
        return None
    return {
        "code": data["code"],
        "label": data["label"],
        "htmlLang": data["htmlLang"],
        "order": data["order"],
        "strings": data["strings"],
        "rules": data["rules"],
    }
