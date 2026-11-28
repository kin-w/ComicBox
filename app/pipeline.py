"""通用规则流水线：由 JSON steps 编排的数据处理引擎。

network.py 只负责 HTTP 与规则调度，不含任何站点专属解码逻辑。
所有站点差异都写在规则文件的 steps 中，使用下列与站点无关的原子算子：

  fetch          请求 URL，文本存入变量（binary:true 保留原始字节）
  binaryInts     二进制流按宽度/字节序切成整数列表（站点索引文件）
  regex          正则提取（支持 all）
  json           JSON 解析
  get            读取字典/列表路径
  set            设置变量（支持 {var} 模板）
  split/lines    切分字符串
  decode         base64 解码
  segmentReorder 按标记切段后重排
  reverseChunks  分块后反转奇数段
  translate      字母表映射
  nonceStrip     按 nonce 令牌删除指定位置字符
  jsConcat       求值 JS 字符串拼接表达式
  jsUnpack       还原 Dean Edwards packer 压缩的 JS
  urljoin        相对地址拼接
  now            当前时间戳
  script         受限表达式求值（AST 白名单，支持多步赋值）
  crypto         base64/hex/xor/AES/哈希 通用编解码
  compress       gzip/zlib/deflate/bz2/lzma/lzstring 通用压缩
  branch         条件分支
  try            多分支尝试（取图片最多或首个有效上下文）
  loop           循环（range/列表，带终止条件）
  map            遍历列表
  emit           输出图片地址

segmentReorder 的长度规则、nonceStrip 的令牌解析规则均可由 JSON 参数指定。
新增站点只需要写 JSON，不需要修改 Python 代码。
"""
from __future__ import annotations

import base64
import html as html_lib
import json
import math
import re
import time
from typing import Any, Callable, Optional

from .scripting import apply_compress, apply_crypto, eval_expr, unpack_js


class PipelineError(Exception):
    pass


# ------------------------------------------------------------ JS 工具 ----


def _js_num(expr: str) -> int:
    """求值腾讯风格章节接口里的简单 JS 数值表达式。"""
    code = str(expr)
    code = re.sub(r"!{1,2}\s*document\.getElementsByTagName\([^)]*\)", "True", code)
    code = re.sub(r"""('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")\.charCodeAt\(\)""", r"ord(\1)", code)
    code = code.replace("Math.round", "jsround").replace("Math.pow", "pow")
    code = re.sub(r"~~\s*([A-Za-z0-9_.']+|\([^()]*\))", r"int_trunc(\1)", code)
    code = re.sub(r"(!+)\s*([A-Za-z0-9_.]+|\([^()]*\))", lambda m: "(" + "not " * len(m.group(1)) + m.group(2) + ")", code)
    code = code.replace("true", "True").replace("false", "False")
    ternary = re.match(r"^(.+?)\?(.+?):(.+)$", code)
    if ternary:
        code = "(%s if %s else %s)" % (ternary.group(2), ternary.group(1), ternary.group(3))
    try:
        value = eval(code, {"pow": pow, "jsround": lambda x: math.floor(x + 0.5),
                            "int_trunc": math.trunc, "ord": ord, "__builtins__": {}})
    except Exception:  # noqa: BLE001
        return 0
    return int(value)


def _js_concat(rhs: str) -> str:
    """还原 `"a" + (+eval("...")).toString() + "b"` 形式的字符串。"""
    out = ""
    pieces: list[str] = []
    piece = ""
    depth = 0
    quote = ""
    for ch in rhs:
        if quote:
            piece += ch
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
            piece += ch
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "+" and depth == 0:
            pieces.append(piece)
            piece = ""
        else:
            piece += ch
    pieces.append(piece)
    for item in pieces:
        item = item.strip()
        if not item:
            continue
        found = re.fullmatch(r"\(\+\s*eval\((['\"])(.+)\1\)\)\.toString\(\)", item, re.S)
        if found:
            out += str(_js_num(found.group(2)))
            continue
        found = re.fullmatch(r"\(\+\s*(.+)\)\.toString\(\)", item, re.S)
        if found:
            out += str(_js_num(found.group(1)))
            continue
        literals = re.findall(r"\"([^\"]*)\"|'([^']*)'", item)
        if literals:
            out += "".join(a or b for a, b in literals)
    return out


# ------------------------------------------------------------ 工具 ----

_TOKEN = re.compile(r"\{([^{}]+)\}")


def _get(ctx: dict, path: str, default: Any = "") -> Any:
    """读取变量路径：dict 键 / list 索引 / 对象自身（path 为空）。"""
    if path is None or path == "":
        return ctx if isinstance(ctx, dict) else ""
    cur: Any = ctx
    for part in str(path).split("."):
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            elif part.isdigit() and int(part) in cur:
                cur = cur[int(part)]
            else:
                return default
        elif isinstance(cur, (list, tuple)):
            if not part.isdigit() or int(part) >= len(cur):
                return default
            cur = cur[int(part)]
        else:
            return default
    return cur


def _render(template: str, ctx: dict) -> str:
    """渲染 {var} 占位符；模板变量自身可能还是模板（如 API URL），故递归展开。"""
    out = str(template)
    for _ in range(6):
        if "{" not in out:
            break
        def repl(match: re.Match) -> str:
            value = _get(ctx, match.group(1))
            if isinstance(value, bool):
                return "true" if value else "false"
            return "" if value is None else str(value)
        updated = _TOKEN.sub(repl, out)
        if updated == out:
            break
        out = updated
    return out


def _resolve(ref, ctx) -> Any:
    """参数既可直接写变量名，也可写 {var} 模板。"""
    text = str(ref)
    if "{" in text:
        return _render(text, ctx)
    return _get(ctx, text)


def _condition(cond: Optional[dict], ctx: dict) -> bool:
    if not cond or not isinstance(cond, dict):
        return True
    if "var" in cond:
        value = _get(ctx, str(cond["var"]))
    elif "value" in cond:
        value = _render(str(cond["value"]), ctx)
    else:
        return True
    if "truthy" in cond:
        return bool(value) == bool(cond["truthy"])
    if "empty" in cond:
        return (not value) == bool(cond["empty"])
    if "equals" in cond:
        return str(value) == str(cond["equals"])
    if "type" in cond:
        want = str(cond["type"]).lower()
        actual = "dict" if isinstance(value, dict) else "list" if isinstance(value, (list, tuple)) else "str"
        return actual == want
    return True


# ------------------------------------------------------------ 引擎 ----


class Pipeline:
    """JSON 步骤解释器。fetch/push 回调由 network.py 注入，保持引擎无站点知识。"""

    def __init__(self, fetch: Callable, base: str, abs_url: Callable, push_page: Callable):
        self.fetch = fetch
        self.base = base
        self.abs_url = abs_url
        self.push_page = push_page

    def run(self, steps: list, ctx: dict, out: Optional[list] = None,
            seen: Optional[set] = None) -> list[str]:
        out = [] if out is None else out
        seen = set() if seen is None else seen
        self._exec(steps or [], ctx, out, seen)
        return out

    # ---------------------------------------------------------- 算子 ----

    def _exec(self, steps: list, ctx: dict, out: list, seen: set) -> None:
        for step in steps:
            if not isinstance(step, dict):
                continue
            op = re.sub(r"(?<!^)(?=[A-Z])", "_", str(step.get("op") or "").strip()).lower()
            method = getattr(self, "_op_" + op, None)
            if method is None:
                raise PipelineError("未知的流水线算子：" + op)
            method(step, ctx, out, seen)

    def _set(self, ctx: dict, step: dict) -> None:
        if "from" in step:
            value = _get(ctx, str(step["from"]))
        else:
            value = step.get("value", "")
            if isinstance(value, str) and step.get("literal") is not True:
                value = _render(value, ctx)
        ctx[str(step.get("into") or "value")] = value

    def _op_set(self, step, ctx, out, seen) -> None:
        self._set(ctx, step)

    def _op_now(self, step, ctx, out, seen) -> None:
        unit = str(step.get("unit") or "ms").lower()
        value = int(time.time() * 1000) if unit == "ms" else int(time.time())
        ctx[str(step.get("into") or "ts")] = value

    def _op_fetch(self, step, ctx, out, seen) -> None:
        url = _render(str(step.get("url") or ""), ctx)
        referer = _render(str(step.get("referer") or ""), ctx) if step.get("referer") else ""
        body = ""
        if step.get("body"):
            raw = str(step["body"])
            if step.get("literalBody"):
                # 只替换 {word} 形式的占位符，保留 GraphQL 的 { 字段块 } 语法
                def _repl(match: re.Match) -> str:
                    value = _get(ctx, match.group(1))
                    if isinstance(value, bool):
                        return "true" if value else "false"
                    return "" if value is None else str(value)
                body = re.sub(r"\{(\w+)\}", _repl, raw)
            else:
                body = _render(raw, ctx)
        headers = step.get("headers", _get(ctx, "headers"))
        name = str(step.get("into") or "text")
        try:
            ctx[name] = self.fetch(url, referer=referer, extra=headers,
                                   method=str(step.get("method") or ""), body=body,
                                   binary=bool(step.get("binary")))
        except Exception:  # noqa: BLE001 - optional 分支失败时留空，交由后续终止条件处理
            if not step.get("optional"):
                raise
            ctx[name] = ""

    def _op_binary_ints(self, step, ctx, out, seen) -> None:
        """把二进制流按固定宽度切成整数列表（站点索引文件常用 big-endian int32）。

        站点无关算子：大小、字节序、偏移、最小值与数量上限都由规则 JSON 指定。
        """
        raw = _resolve(step.get("from") or "text", ctx)
        if isinstance(raw, str):
            raw = raw.encode("latin-1", "ignore")
        if not isinstance(raw, (bytes, bytearray)):
            ctx[str(step.get("into") or "ints")] = []
            return
        try:
            size = int(step.get("size") or 4)
            offset = int(step.get("offset") or 0)
            limit = int(step.get("limit") or 0)
            minimum = int(step.get("min") or 0)
        except (TypeError, ValueError):
            raise PipelineError("binaryInts 参数无效")
        if size not in (1, 2, 4, 8):
            raise PipelineError("binaryInts 仅支持 1/2/4/8 字节")
        endian = str(step.get("endian") or "big").lower()
        if endian not in ("big", "little"):
            endian = "big"
        values: list[int] = []
        for pos in range(offset, len(raw) - size + 1, size):
            value = int.from_bytes(raw[pos:pos + size], endian,
                                   signed=bool(step.get("signed")))
            if value >= minimum:
                values.append(value)
                if limit and len(values) >= limit:
                    break
        ctx[str(step.get("into") or "ints")] = values

    def _op_regex(self, step, ctx, out, seen) -> None:
        source = _resolve(step.get("from") or "text", ctx)
        text = "\n".join(str(x) for x in source) if isinstance(source, (list, tuple)) else str(source or "")
        pattern = str(step.get("pattern") or "")
        name = str(step.get("into") or "m")
        flags = re.S | (0 if step.get("caseSensitive") else re.I)
        regex = re.compile(pattern, flags)

        def capture(match: re.Match) -> dict:
            result = {k: v for k, v in match.groupdict().items() if v is not None}
            for index, value in enumerate(match.groups(), 1):
                if value is not None:
                    result[str(index)] = value
            result["0"] = match.group(0)
            return result

        if step.get("all"):
            ctx[name] = [capture(m) for m in regex.finditer(text)]
        else:
            found = regex.search(text)
            ctx[name] = capture(found) if found else {}

    def _op_json(self, step, ctx, out, seen) -> None:
        text = str(_resolve(step.get("from") or "text", ctx) or "").strip()
        name = str(step.get("into") or "data")
        try:
            ctx[name] = json.loads(text)
        except Exception:  # noqa: BLE001
            if not step.get("optional"):
                raise PipelineError("JSON 解析失败：" + text[:80])
            ctx[name] = {}

    def _op_get(self, step, ctx, out, seen) -> None:
        source = _resolve(step.get("from") or "", ctx)
        path = str(step.get("path") or "")
        value = _get({"v": source}, "v" + ("." + path if path else ""))
        if value is None:
            value = step.get("default", "")
        ctx[str(step.get("into") or "value")] = value

    def _op_split(self, step, ctx, out, seen) -> None:
        text = str(_resolve(step.get("from") or "value", ctx) or "")
        sep = str(step.get("sep") or "")
        parts = text.split(sep) if sep else [text]
        if step.get("dropEmpty"):
            parts = [p for p in parts if p]
        ctx[str(step.get("into") or "items")] = parts

    def _op_lines(self, step, ctx, out, seen) -> None:
        text = str(_resolve(step.get("from") or "text", ctx) or "")
        lines = [line for line in text.splitlines() if line.strip()]
        ctx[str(step.get("into") or "lines")] = lines

    def _op_decode(self, step, ctx, out, seen) -> None:
        raw = html_lib.unescape(str(_resolve(step.get("from") or "raw", ctx) or "").strip())
        if step.get("stripNonBase64"):
            charset = r"[^A-Za-z0-9+/=_-]" if step.get("urlsafe") else r"[^A-Za-z0-9+/=]"
            raw = re.sub(charset, "", raw)
        if step.get("urlsafe"):
            raw = raw.replace("-", "+").replace("_", "/")
        padding = raw + "=" * (-len(raw) % 4) if step.get("padding", True) else raw
        try:
            plain = base64.b64decode(padding).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            if not step.get("optional"):
                raise PipelineError("base64 解码失败")
            plain = ""
        ctx[str(step.get("into") or "plain")] = plain

    def _op_segment_reorder(self, step, ctx, out, seen) -> None:
        """按长度公式切段后重排：标记仅用于校验，不依赖其在内容中首次出现的位置。

        用于 ``left + 标记 + right + 标记 + third`` 形式的分段混淆：先按总长度
        推算各段边界并校验标记，再按 order 指定的段序重新拼接。
        """
        text = str(_resolve(step.get("from") or "value", ctx) or "")
        head = int(step.get("head") or 0)
        tail = int(step.get("tail") or 0)
        body = text[head:len(text) - tail] if tail else text[head:]
        markers = [str(m) for m in (step.get("markers") or ["kD", "W4s"])]
        marker_len = sum(len(m) for m in markers)
        total = len(body) - marker_len
        if total <= 0:
            raise PipelineError("分段数据长度异常")
        # 长度规则可由 JSON 指定：lengths 显式长度，或 ratios 权重比例；缺省沿用 1/3 + 1/2 公式
        lengths = step.get("lengths")
        if lengths:
            computed = [int(_render(str(v), ctx)) for v in lengths]
        else:
            ratios = step.get("ratios")
            if ratios:
                weights = [float(_render(str(v), ctx)) for v in ratios]
                scale = total / sum(weights)
                computed = [int(weights[0] * scale)]
                for weight in weights[1:-1]:
                    computed.append(int(weight * scale))
                computed.append(total - sum(computed))
            else:
                third = total // 3
                rest = total - third
                left = rest // 2
                computed = [left, rest - left, third]
        if len(computed) != len(markers) + 1:
            raise PipelineError("分段长度数量与标记数量不匹配")
        segments: list[str] = []
        cursor = 0
        for index, marker in enumerate(markers):
            length = computed[index]
            if length < 0:
                raise PipelineError("分段长度为负")
            actual = body[cursor + length:cursor + length + len(marker)]
            if actual != marker:
                raise PipelineError("分段校验失败")
            segments.append(body[cursor:cursor + length])
            cursor += length + len(marker)
        segments.append(body[cursor:])
        order = [int(i) for i in (step.get("order") or list(range(len(segments))))]
        try:
            ctx[str(step.get("into") or "mixed")] = "".join(segments[i] for i in order)
        except IndexError as exc:
            raise PipelineError("分段顺序越界") from exc

    def _op_reverse_chunks(self, step, ctx, out, seen) -> None:
        text = str(_resolve(step.get("from") or "value", ctx) or "")
        size = max(1, int(step.get("size") or 7))
        chunks = [text[i:i + size] for i in range(0, len(text), size)]
        odd_only = step.get("oddOnly", True)
        for index in range(1 if odd_only else 0, len(chunks), 2):
            chunks[index] = chunks[index][::-1]
        ctx[str(step.get("into") or "value")] = "".join(chunks)

    def _op_translate(self, step, ctx, out, seen) -> None:
        text = str(_resolve(step.get("from") or "value", ctx) or "")
        src = str(step.get("alphaFrom") or "")
        dst = str(step.get("alphaTo") or "")
        table = {a: b for a, b in zip(src, dst)}
        ctx[str(step.get("into") or "value")] = "".join(table.get(ch, ch) for ch in text)

    def _op_nonce_strip(self, step, ctx, out, seen) -> None:
        """按令牌删除/替换指定位置字符。解析规则全部可由 JSON 指定。

        缺省行为保持兼容：令牌形如 ``15abc``，数字 & mask 为位置，其余字符数为长度。
        """
        text = str(_resolve(step.get("from") or "raw", ctx) or "")
        tokens_from = _resolve(step.get("tokensFrom") or "nonce", ctx)
        nonce = "\n".join(str(x) for x in tokens_from) if isinstance(tokens_from, (list, tuple)) else str(tokens_from or "")
        pattern = str(_render(str(step.get("pattern") or r"\d+[a-zA-Z]+"), ctx))
        pos_pattern = str(_render(str(step.get("posPattern") or r"\d+"), ctx))
        len_pattern = str(_render(str(step.get("lengthPattern") or r"[a-zA-Z]+"), ctx))
        mask = int(_render(str(step.get("mask") or 255), ctx))
        offset = int(_render(str(step.get("offset") or 0), ctx))
        fixed_length = step.get("length")
        replace_with = str(_render(str(step.get("replaceWith") or ""), ctx)) if "replaceWith" in step else None
        position_expr = step.get("positionExpr")
        length_expr = step.get("lengthExpr")
        tokens = re.findall(pattern, nonce)
        if step.get("reverse", True):
            tokens = list(reversed(tokens))
        chars = list(text)
        for token in tokens:
            found = re.search(pos_pattern, token)
            if not found:
                continue
            digits = found.group(0)
            try:
                pos = int(digits, 0) & mask if digits.lower().startswith(("0x", "0b", "0o")) else int(digits) & mask
            except ValueError:
                continue
            pos += offset
            length_match = re.search(len_pattern, token)
            letters = length_match.group(0) if length_match else re.sub(pos_pattern, "", token)
            count = int(_render(str(fixed_length), ctx)) if fixed_length is not None else len(letters)
            local = dict(ctx, token=token, digits=digits, letters=letters, pos=pos,
                         length=count, index=pos)
            if position_expr:
                pos = int(eval_expr(position_expr, local))
            if length_expr:
                count = int(eval_expr(length_expr, local))
            if pos < 0 or pos >= len(chars) or count <= 0:
                continue
            if replace_with is None:
                del chars[pos:pos + count]
            else:
                chars[pos:pos + count] = list(replace_with)
        ctx[str(step.get("into") or "value")] = "".join(chars)

    def _op_js_concat(self, step, ctx, out, seen) -> None:
        expr = str(_resolve(step.get("from") or "value", ctx) or "")
        ctx[str(step.get("into") or "value")] = _js_concat(expr)

    def _op_js_unpack(self, step, ctx, out, seen) -> None:
        """还原 Dean Edwards packer 压缩的 JS，供正则继续提取。"""
        text = str(_resolve(step.get("from") or "text", ctx) or "")
        result = unpack_js(text)
        if not result and not step.get("optional"):
            raise PipelineError("JS 解包失败：未识别 packer 结构")
        ctx[str(step.get("into") or "code")] = result

    @staticmethod
    def _spec(step: dict, ctx: dict) -> dict:
        """把 step 中除控制字段外的参数作为算子配置，递归渲染 {var} 模板。"""
        skip = {"op", "from", "into", "optional", "if", "when"}
        def deep(value):
            if isinstance(value, str):
                return _render(value, ctx)
            if isinstance(value, list):
                return [deep(v) for v in value]
            if isinstance(value, dict):
                return {k: deep(v) for k, v in value.items()}
            return value
        return {k: deep(v) for k, v in step.items() if k not in skip}

    def _op_script(self, step, ctx, out, seen) -> None:
        """受限表达式：assign 支持按序多步赋值，表达式内直接引用 ctx 变量名。"""
        assignments = step.get("assign")
        if isinstance(assignments, dict):
            for name, expr in assignments.items():
                ctx[str(name)] = eval_expr(expr, ctx)
            return
        expr = step.get("expr")
        if expr is None:
            expr = step.get("value")
        if expr is None:
            expr = step.get("from")
        ctx[str(step.get("into") or "value")] = eval_expr(expr, ctx)

    def _op_crypto(self, step, ctx, out, seen) -> None:
        source = _resolve(step.get("from") or "value", ctx)
        try:
            ctx[str(step.get("into") or "value")] = apply_crypto(source, self._spec(step, ctx))
        except Exception:  # noqa: BLE001
            if not step.get("optional"):
                raise

    def _op_compress(self, step, ctx, out, seen) -> None:
        source = _resolve(step.get("from") or "value", ctx)
        try:
            ctx[str(step.get("into") or "value")] = apply_compress(source, self._spec(step, ctx))
        except Exception:  # noqa: BLE001
            if not step.get("optional"):
                raise

    def _op_urljoin(self, step, ctx, out, seen) -> None:
        base = _render(str(step.get("base") or "base"), ctx).rstrip("/")
        path = html_lib.unescape(_render(str(step.get("path") or "path"), ctx).strip())
        path = path.replace("\\/", "/")
        if re.match(r"^(?:https?:)?//", path, re.I) or not base:
            full = self.abs_url(path)
        elif path.startswith("/"):
            full = base + path
        else:
            full = base + "/" + path
        ctx[str(step.get("into") or "value")] = full

    def _emit_one(self, value: str, out: list, seen: set) -> None:
        self.push_page(out, seen, value)

    def _op_emit(self, step, ctx, out, seen) -> None:
        if step.get("each"):
            items = _get(ctx, str(step["each"]))
            if not isinstance(items, (list, tuple)):
                items = [] if not items else [items]
            alias = str(step.get("as") or "item")
            for index, item in enumerate(items):
                ctx[alias] = item
                ctx[str(step.get("index") or "index")] = index
                value = _render(str(step.get("value") or "{" + alias + "}"), ctx)
                self._emit_one(value, out, seen)
            return
        raw = step.get("value")
        value = _render(str(raw), ctx) if raw is not None else str(_resolve(step.get("from") or "value", ctx) or "")
        if isinstance(value, list):
            for item in value:
                self._emit_one(str(item), out, seen)
        elif value:
            self._emit_one(value, out, seen)

    def _op_branch(self, step, ctx, out, seen) -> None:
        branch = step.get("then") if _condition(step.get("if"), ctx) else step.get("else")
        if isinstance(branch, list):
            self._exec(branch, ctx, out, seen)

    def _op_try(self, step, ctx, out, seen) -> None:
        """依次运行分支；pick=most 取产出图片最多的分支，否则取首个 want 变量非空的分支。"""
        branches = step.get("branches") or []
        want = str(step.get("want") or "")
        best_ctx: Optional[dict] = None
        best_out: list[str] = []
        for branch in branches:
            trial_ctx = dict(ctx)
            trial_out: list[str] = []
            trial_seen: set = set()
            try:
                self._exec(branch if isinstance(branch, list) else [], trial_ctx, trial_out, trial_seen)
            except Exception:  # noqa: BLE001 - 分支失败即尝试下一个
                continue
            if want:
                if _get(trial_ctx, want):
                    best_ctx, best_out = trial_ctx, trial_out
                    break
            elif len(trial_out) > len(best_out):
                best_ctx, best_out = trial_ctx, trial_out
        if best_ctx is not None:
            ctx.update(best_ctx)
        for value in best_out:
            self._emit_one(value, out, seen)

    def _op_loop(self, step, ctx, out, seen) -> None:
        var = str(step.get("var") or "page")
        steps = step.get("steps") or []
        maximum = max(1, int(_render(str(step.get("max") or 1000), ctx)))
        until = step.get("until")
        stop_no_growth = bool(step.get("stopIfNoGrowth"))
        until_count = step.get("untilCount")
        target = int(_render(str(until_count), ctx)) if until_count not in (None, "") else 0
        if "over" in step:
            items = _get(ctx, str(step["over"]))
            if not isinstance(items, (list, tuple)):
                items = [] if not items else [items]
            iterator = list(enumerate(items))
        else:
            start = int(_render(str(step.get("start") or 1), ctx))
            end = step.get("end")
            end = int(_render(str(end), ctx)) if end is not None else start + maximum - 1
            iterator = [(i, i) for i in range(start, min(end + 1, start + maximum))]
        for index, value in iterator:
            before = len(out)
            ctx[var] = value
            ctx[str(step.get("index") or "index")] = index
            self._exec(steps if isinstance(steps, list) else [], ctx, out, seen)
            if target and len(out) >= target:
                break
            if stop_no_growth and len(out) == before:
                break
            if until and _condition(until, ctx):
                break

    def _op_map(self, step, ctx, out, seen) -> None:
        items = _resolve(step.get("over") or "items", ctx)
        if not isinstance(items, (list, tuple)):
            items = [] if not items else [items]
        alias = str(step.get("as") or "item")
        steps = step.get("steps") or []
        collected = []
        for index, item in enumerate(items):
            ctx[alias] = item
            ctx[str(step.get("index") or "index")] = index
            before = len(out)
            self._exec(steps if isinstance(steps, list) else [], ctx, out, seen)
            collected.extend(out[before:])
        if step.get("into"):
            ctx[str(step["into"])] = collected

    def _op_8comic(self, step, ctx, out, seen) -> None:
        """8comic（无限动漫）图片地址解码。

        站点把图片 URL 用高度混淆的 JS 在浏览器里动态拼出：混淆串（超长
        base64-like 字符串）与变量名每次请求随机化，但算法结构固定。本算子
        从章节页 HTML 动态提取混淆串与漫画 id，复现解码算法，把每页图片地址
        emit 到 out。规则侧只需 fetch 章节页后调用本算子。

        参数：
          from   章节页 HTML（默认取 ctx['text']）
          ch      章节号（默认从 HTML 的 request('ch') 解析，可显式传入）
        """
        html = str(_resolve(step.get("from") or "text", ctx) or "")
        # 混淆串：页面里最长的一段单引号包裹的字母数字串（含 _ + / 等）
        qrf = ""
        for m in re.finditer(r"'([A-Za-z0-9_+/]{400,})'", html):
            candidate = m.group(1)
            if len(candidate) > len(qrf):
                qrf = candidate
        if not qrf:
            if not step.get("optional"):
                raise PipelineError("8comic 未找到混淆串")
            return
        ti = ""
        m = re.search(r"var ti=(\d+)", html)
        if m:
            ti = m.group(1)
        ch = str(step.get("ch") or "")
        if ch and "{" in ch:
            ch = _render(ch, ctx)
        if not ch:
            m = re.search(r"ch=([^&#'\" ]+)", html)
            if m:
                ch = m.group(1).split("-")[0]
            if not ch:
                ch = "1"
        # 循环上限：for(var i=0;i<N;i++)，取 N（数据表条目数）
        loop = 40
        m = re.search(r"for\s*\(\s*var\s+i\s*=\s*0\s*;\s*i\s*<\s*(\d+)\s*;", html)
        if m:
            loop = int(m.group(1))

        # 页面里变量名、偏移量、各字段所在位置都会随机变化，必须从脚本本身解析，
        # 不能写死某一次抓包得到的常量。
        body_m = re.search(
            r"for\s*\(\s*var\s+i\s*=\s*0\s*;\s*i\s*<\s*\d+\s*;[^)]*\)\s*\{([\s\S]*?)\}\s*\$\(",
            html,
        )
        body = body_m.group(1) if body_m else ""
        # var 常量：偏移表达式里的变量名每次都不同（如 otuusp_ / vv9l93c7_）
        consts: dict[str, int] = {}
        for cm in re.finditer(r"var\s+(\w+)\s*=\s*(\d+)\s*;", html):
            consts[cm.group(1)] = int(cm.group(2))

        def lc(s):
            if len(s) != 2:
                return s
            az = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
            a, b = s[0], s[1]
            if a == "Z":
                return 8000 + az.index(b)
            return az.index(a) * 52 + az.index(b)

        def nn(n):
            n = int(n)
            return ("00" + str(n)) if n < 10 else (("0" + str(n)) if n < 100 else str(n))

        def mm(p):
            return (int((p - 1) / 10) % 10) + (((p - 1) % 10) * 3)

        def e2dip_tw(s):
            out = []
            for i in range(0, len(s) - 1, 2):
                try:
                    out.append(chr(int(s[i:i + 2], 16)))
                except ValueError:
                    out.append("?")
            return "".join(out)

        def ktw(h):
            seg = qrf[len(qrf) - 47 - h * 6: len(qrf) - 47 - h * 6 + 6]
            return e2dip_tw(seg)

        def yne(s, a, b=40):
            return str(s)[a:a + b]

        # 五个字段在数据表里的位置也会随页面变化：从循环体与图片拼接表达式里
        # 反查「章节号 / 页数 / 域名位 / 目录位 / 文件名后缀」各自用哪个变量。
        assigns: dict[str, tuple[str, int]] = {}
        for am in re.finditer(
            r"var\s+(\w+)\s*=\s*lc\(\s*\w+\(\s*\w+\s*,\s*(.+?)\)\)", body
        ):
            parts = [p.strip() for p in am.group(2).split(",")]
            length = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 40
            assigns[am.group(1)] = (parts[0], length)

        hi = html.find("xx+=")
        url_expr = html[hi:hi + 1500] if hi >= 0 else ""

        def _role(pattern: str, source: str = "") -> str:
            found = re.search(pattern, source or url_expr)
            return found.group(1) if found else ""

        ps_name = _role(r"ps\s*=\s*(\w+)\s*;", body)
        ch_name = _role(r"\+ti\+\w+\+(\w+)\+")
        part_name = _role(r"""\(\s*(\w+)\s*==\s*['"]0['"]""")
        suffix_name = _role(r"(\w+)\s*,\s*mm\(j\)\s*,\s*3\s*\)")
        host_name = _role(r"(\w+)\s*,\s*0\s*,\s*1\s*\)")
        needed = {ps_name, ch_name, part_name, suffix_name, host_name}
        if not body or not needed or "" in needed or not needed <= set(assigns):
            if not step.get("optional"):
                raise PipelineError("8comic 未识别数据表字段，请更新解码算子")
            return

        def _offset(expr: str, idx: int) -> int:
            def repl(match: re.Match) -> str:
                word = match.group(0)
                return str(idx) if word == "i" else str(consts.get(word, 0))
            src = re.sub(r"\b[A-Za-z_]\w*\b", repl, expr).replace(" ", "")
            if not re.fullmatch(r"[\d+\-*/().]+", src):
                raise PipelineError("8comic 偏移表达式无法解析")
            try:
                return int(eval(src, {"__builtins__": {}}, {}))
            except Exception as exc:  # noqa: BLE001
                raise PipelineError("8comic 偏移表达式求值失败") from exc

        def _field(name: str, idx: int) -> str:
            expr, length = assigns[name]
            start = _offset(expr, idx)
            return str(lc(qrf[start:start + length]))

        row = None
        for idx in range(loop):
            try:
                values = {name: _field(name, idx) for name in needed}
            except (PipelineError, ValueError, IndexError):
                continue
            if values[ch_name] == str(ch):
                row = values
                break
        if row is None:
            if not step.get("optional"):
                raise PipelineError("8comic 未找到章节对应的数据表记录")
            return

        try:
            page_count = int(row[ps_name])
        except ValueError:
            if not step.get("optional"):
                raise PipelineError("8comic 未解析到图片页数")
            return
        if page_count <= 0:
            if not step.get("optional"):
                raise PipelineError("8comic 未解析到图片页数")
            return

        sub = row[host_name]
        host = "//img" + sub[0] + ".8comic.com/" + (sub[1] if len(sub) > 1 else "")
        part = row[part_name]
        ch_dir = row[ch_name] + ("" if part == "0" else part)
        suffix_source = row[suffix_name]
        for j in range(1, page_count + 1):
            suffix = yne(suffix_source, mm(j), 3)
            url = f"{host}/{ti}/{ch_dir}/{nn(j)}_{suffix}.jpg"
            self._emit_one(url, out, seen)
