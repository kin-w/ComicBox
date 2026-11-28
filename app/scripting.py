"""站点无关的数据变换原语：受限表达式、编解码、压缩、AES、LZString。

本模块不含任何站点知识，供 pipeline.py 的 script/crypto/compress 算子调用。
不依赖第三方加密库，因此部署环境无需额外安装依赖。
"""
from __future__ import annotations

import ast
import base64
import bz2
import gzip
import hashlib
import lzma
import operator
import re
import zlib
from typing import Any


class ScriptError(Exception):
    pass


# ------------------------------------------------------------ 受限表达式 ----

_MAX_EXPR_LEN = 20000
_MAX_AST_NODES = 1500
_MAX_SHIFT = 4096
_MAX_POW = 4096

_BINARY = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.Pow: operator.pow, ast.BitAnd: operator.and_, ast.BitOr: operator.or_,
    ast.BitXor: operator.xor, ast.LShift: operator.lshift, ast.RShift: operator.rshift,
}
_UNARY = {
    ast.UAdd: operator.pos, ast.USub: operator.neg, ast.Invert: operator.invert,
    ast.Not: operator.not_,
}
_COMPARE = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, bytes, bytearray)):
        return int.from_bytes(bytes(value), "big") if isinstance(value, (bytes, bytearray)) else value
    if isinstance(value, str):
        return int(value, 0) if value.lower().startswith(("0x", "0b", "0o")) else int(value)
    return int(value)


def _fn_hex_to_bytes(value: Any) -> bytes:
    return bytes.fromhex(str(value).replace(" ", "").replace("0x", ""))


def _fn_b64decode(value: Any) -> str:
    raw = str(value).strip()
    return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "ignore")


def _fn_b64encode(value: Any) -> str:
    return base64.b64encode(str(value).encode("utf-8")).decode("ascii")


def _fn_get(obj: Any, key: Any, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    if isinstance(obj, (list, tuple, str)):
        try:
            return obj[int(key)]
        except (ValueError, IndexError, TypeError):
            return default
    return default


def _fn_ord(value: Any) -> int:
    text = str(value)
    return ord(text[0]) if text else 0


def _fn_chr(value: Any) -> str:
    try:
        return chr(_as_int(value))
    except (ValueError, OverflowError):
        return ""


def _fn_slice(value: Any, start: Any = 0, stop: Any = None, step: Any = None) -> Any:
    a = None if start is None else _as_int(start)
    b = None if stop is None else _as_int(stop)
    c = None if step is None else _as_int(step)
    return value[a:b:c]


def _fn_join(items: Any, sep: Any = "") -> str:
    return str(sep).join(str(x) for x in items)


def _fn_hash(value: Any, algo: str = "md5") -> str:
    return hashlib.new(str(algo), to_bytes(value, "text")).hexdigest()


_METHODS: dict[type, dict[str, Any]] = {
    str: {
        "upper": lambda s: s.upper(), "lower": lambda s: s.lower(),
        "strip": lambda s: s.strip(), "replace": lambda s, a, b: s.replace(str(a), str(b)),
        "split": lambda s, sep: s.split(str(sep)), "find": lambda s, x: s.find(str(x)),
        "index": lambda s, x: s.index(str(x)), "startswith": lambda s, x: s.startswith(str(x)),
        "endswith": lambda s, x: s.endswith(str(x)), "join": lambda s, items: s.join(str(i) for i in items),
        "zfill": lambda s, n: s.zfill(int(n)), "encode": lambda s, enc="utf-8": s.encode(str(enc), "ignore"),
    },
    bytes: {"hex": lambda b: b.hex(), "decode": lambda b, enc="utf-8": b.decode(str(enc), "ignore")},
    list: {"reverse": lambda x: list(reversed(x)), "copy": lambda x: list(x), "count": lambda x, v: x.count(v)},
    dict: {"get": lambda d, k, default="": d.get(k, default),
           "keys": lambda d: list(d.keys()), "values": lambda d: list(d.values()),
           "items": lambda d: list(d.items())},
}


_FUNCTIONS = {
    "len": len, "int": _as_int, "str": str, "float": float, "bool": bool,
    "hex": hex, "abs": abs, "min": min, "max": max, "round": round,
    "sum": sum, "sorted": sorted, "list": list, "tuple": tuple,
    "range": range, "reversed": lambda x: list(reversed(x)),
    "ord": _fn_ord, "chr": _fn_chr, "slice": _fn_slice, "join": _fn_join,
    "split": lambda s, sep: str(s).split(str(sep)),
    "replace": lambda s, a, b: str(s).replace(str(a), str(b)),
    "strip": lambda s: str(s).strip(),
    "upper": lambda s: str(s).upper(), "lower": lambda s: str(s).lower(),
    "find": lambda s, sub: str(s).find(str(sub)),
    "index": lambda s, sub: str(s).index(str(sub)),
    "startswith": lambda s, sub: str(s).startswith(str(sub)),
    "endswith": lambda s, sub: str(s).endswith(str(sub)),
    "get": _fn_get,
    "hex_to_bytes": _fn_hex_to_bytes,
    "bytes_to_hex": lambda b: bytes(b).hex(),
    "b64decode": _fn_b64decode, "b64encode": _fn_b64encode,
    "hash": _fn_hash,
    "floor": lambda x: int(x // 1), "ceil": lambda x: int(-(-x // 1)),
}


def _eval_node(node: ast.AST, ctx: dict) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id == "True":
            return True
        if node.id == "False":
            return False
        if node.id == "None":
            return None
        if node.id in ctx:
            return ctx[node.id]
        if node.id in _FUNCTIONS:
            return _FUNCTIONS[node.id]
        raise ScriptError("未知标识符：" + node.id)
    if isinstance(node, ast.BinOp):
        op = _BINARY.get(type(node.op))
        if op is None:
            raise ScriptError("不支持的运算符：" + type(node.op).__name__)
        left = _eval_node(node.left, ctx)
        right = _eval_node(node.right, ctx)
        if isinstance(node.op, ast.Pow):
            exponent = _as_int(right)
            if abs(exponent) > _MAX_POW:
                raise ScriptError("幂运算指数过大")
        if isinstance(node.op, (ast.LShift, ast.RShift)):
            if abs(_as_int(right)) > _MAX_SHIFT:
                raise ScriptError("移位位数过大")
        try:
            return op(left, right)
        except Exception as exc:  # noqa: BLE001
            raise ScriptError("表达式运算失败：" + str(exc)) from exc
    if isinstance(node, ast.UnaryOp):
        op = _UNARY.get(type(node.op))
        if op is None:
            raise ScriptError("不支持的一元运算符")
        return op(_eval_node(node.operand, ctx))
    if isinstance(node, ast.BoolOp):
        values = [_eval_node(v, ctx) for v in node.values]
        if isinstance(node.op, ast.And):
            return all(values)
        if isinstance(node.op, ast.Or):
            return any(values)
        raise ScriptError("不支持的逻辑运算符")
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, ctx)
        for op_node, comparator in zip(node.ops, node.comparators):
            op = _COMPARE.get(type(op_node))
            if op is None:
                raise ScriptError("不支持的比较运算符")
            right = _eval_node(comparator, ctx)
            if not op(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        cond = _eval_node(node.test, ctx)
        return _eval_node(node.body if cond else node.orelse, ctx)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        values = [_eval_node(v, ctx) for v in node.elts]
        return tuple(values) if isinstance(node, ast.Tuple) else values
    if isinstance(node, ast.Dict):
        return {
            _eval_node(k, ctx): _eval_node(v, ctx)
            for k, v in zip(node.keys, node.values)
        }
    if isinstance(node, ast.Subscript):
        value = _eval_node(node.value, ctx)
        if isinstance(node.slice, ast.Slice):
            lower = _eval_node(node.slice.lower, ctx) if node.slice.lower is not None else None
            upper = _eval_node(node.slice.upper, ctx) if node.slice.upper is not None else None
            step = _eval_node(node.slice.step, ctx) if node.slice.step is not None else None
            index = slice(lower, upper, step)
        else:
            index = _eval_node(node.slice, ctx)
        try:
            return value[index]
        except Exception as exc:  # noqa: BLE001
            raise ScriptError("索引访问失败：" + str(exc)) from exc
    if isinstance(node, ast.Call):
        if node.keywords:
            raise ScriptError("函数调用不支持关键字参数")
        args = [_eval_node(a, ctx) for a in node.args]
        if isinstance(node.func, ast.Name) and node.func.id in _FUNCTIONS:
            fn = _FUNCTIONS[node.func.id]
            try:
                return fn(*args)
            except Exception as exc:  # noqa: BLE001
                raise ScriptError("函数调用失败：" + str(exc)) from exc
        if isinstance(node.func, ast.Attribute):
            owner = _eval_node(node.func.value, ctx)
            method = _METHODS.get(type(owner), {}).get(node.func.attr)
            if method is None:
                raise ScriptError("不允许调用方法：" + node.func.attr)
            try:
                return method(owner, *args)
            except Exception as exc:  # noqa: BLE001
                raise ScriptError("方法调用失败：" + str(exc)) from exc
        raise ScriptError("只允许调用白名单函数")
    raise ScriptError("不支持的语法：" + type(node).__name__)


def eval_expr(expr: str, ctx: dict | None = None) -> Any:
    """求值受限 Python 表达式；仅开放白名单函数与变量，不执行语句。"""
    code = str(expr)
    if len(code) > _MAX_EXPR_LEN:
        raise ScriptError("表达式过长")
    try:
        tree = ast.parse(code, mode="eval")
    except SyntaxError as exc:
        raise ScriptError("表达式语法错误：" + str(exc)) from exc
    if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
        raise ScriptError("表达式过于复杂")
    return _eval_node(tree.body, dict(ctx or {}))


# ------------------------------------------------------------ 字节转换 ----


def to_bytes(value: Any, encoding: str = "text") -> bytes:
    """按 input 指定方式把值转为字节：text/hex/base64/latin1/int。"""
    mode = str(encoding or "text").lower()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    text = str(value if value is not None else "")
    if mode == "hex":
        return bytes.fromhex(text.replace(" ", "").replace("0x", ""))
    if mode == "base64":
        raw = text.strip()
        return base64.b64decode(raw + "=" * (-len(raw) % 4))
    if mode == "base64url":
        raw = text.strip().replace("-", "+").replace("_", "/")
        return base64.b64decode(raw + "=" * (-len(raw) % 4))
    if mode == "latin1":
        return text.encode("latin-1", "ignore")
    if mode == "int":
        return int(text, 0).to_bytes(max(1, (int(text, 0).bit_length() + 7) // 8), "big")
    return text.encode("utf-8", "ignore")


def from_bytes(value: bytes, encoding: str = "text") -> Any:
    mode = str(encoding or "text").lower()
    if mode == "hex":
        return value.hex()
    if mode == "base64":
        return base64.b64encode(value).decode("ascii")
    if mode == "base64url":
        return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
    if mode == "latin1":
        return value.decode("latin-1")
    if mode == "int":
        return int.from_bytes(value, "big")
    return value.decode("utf-8", "ignore")


# ------------------------------------------------------------ 经典密码 ----

_SBOX = [
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
]
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i


def _xtime(value: int) -> int:
    return ((value << 1) & 0xFF) ^ (0x1B if value & 0x80 else 0)


def _gmul(a: int, b: int) -> int:
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        a = _xtime(a)
        b >>= 1
    return result & 0xFF


def _aes_expand_key(key: bytes) -> tuple[list[list[int]], int]:
    if len(key) not in (16, 24, 32):
        raise ScriptError("AES 密钥长度必须为 16/24/32 字节")
    nk = len(key) // 4
    rounds = nk + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (rounds + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = [_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= rcon
            rcon = _xtime(rcon)
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([a ^ b for a, b in zip(words[i - nk], temp)])
    return words, rounds


def _aes_encrypt_block(block: bytes, words: list[list[int]], rounds: int) -> bytes:
    state = [block[i] ^ words[i // 4][i % 4] for i in range(16)]
    for rnd in range(1, rounds):
        state = [_SBOX[b] for b in state]
        old = state[:]
        for row in range(1, 4):
            for col in range(4):
                state[4 * col + row] = old[4 * ((col + row) % 4) + row]
        for col in range(4):
            a0, a1, a2, a3 = state[4 * col:4 * col + 4]
            state[4 * col:4 * col + 4] = [
                _xtime(a0) ^ (_xtime(a1) ^ a1) ^ a2 ^ a3,
                a0 ^ _xtime(a1) ^ (_xtime(a2) ^ a2) ^ a3,
                a0 ^ a1 ^ _xtime(a2) ^ (_xtime(a3) ^ a3),
                (_xtime(a0) ^ a0) ^ a1 ^ a2 ^ _xtime(a3),
            ]
        rk = [b for word in words[4 * rnd:4 * rnd + 4] for b in word]
        state = [a ^ b for a, b in zip(state, rk)]
    state = [_SBOX[b] for b in state]
    old = state[:]
    for row in range(1, 4):
        for col in range(4):
            state[4 * col + row] = old[4 * ((col + row) % 4) + row]
    rk = [b for word in words[4 * rounds:4 * rounds + 4] for b in word]
    return bytes(a ^ b for a, b in zip(state, rk))


def _aes_decrypt_block(block: bytes, words: list[list[int]], rounds: int) -> bytes:
    state = [block[i] ^ words[4 * rounds + i // 4][i % 4] for i in range(16)]
    for rnd in range(rounds - 1, 0, -1):
        old = state[:]
        for row in range(1, 4):
            for col in range(4):
                state[4 * col + row] = old[4 * ((col - row) % 4) + row]
        state = [_INV_SBOX[b] for b in state]
        rk = [b for word in words[4 * rnd:4 * rnd + 4] for b in word]
        state = [a ^ b for a, b in zip(state, rk)]
        for col in range(4):
            a0, a1, a2, a3 = state[4 * col:4 * col + 4]
            state[4 * col:4 * col + 4] = [
                _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9),
                _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13),
                _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11),
                _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14),
            ]
    old = state[:]
    for row in range(1, 4):
        for col in range(4):
            state[4 * col + row] = old[4 * ((col - row) % 4) + row]
    state = [_INV_SBOX[b] for b in state]
    rk = [b for word in words[0:4] for b in word]
    return bytes(a ^ b for a, b in zip(state, rk))


def aes_crypt(data: bytes, key: bytes, mode: str = "cbc", iv: bytes | None = None,
              decrypt: bool = False, padding: str = "pkcs7") -> bytes:
    words, rounds = _aes_expand_key(key)
    mode = str(mode or "cbc").lower()
    block_fn = _aes_decrypt_block if decrypt else _aes_encrypt_block
    if mode == "ecb":
        out = b"".join(block_fn(data[i:i + 16], words, rounds)
                       for i in range(0, len(data), 16))
    else:
        if not iv or len(iv) != 16:
            raise ScriptError("CBC 模式需要 16 字节 IV")
        out = b""
        previous = iv
        for i in range(0, len(data), 16):
            block = data[i:i + 16]
            if decrypt:
                plain = block_fn(block, words, rounds)
                out += bytes(a ^ b for a, b in zip(plain, previous))
                previous = block
            else:
                mixed = bytes(a ^ b for a, b in zip(block, previous))
                previous = block_fn(mixed, words, rounds)
                out += previous
    if padding == "pkcs7" and not decrypt:
        # 调用方应先补位；此处仅校验对齐
        if len(data) % 16:
            raise ScriptError("PKCS7 模式下数据长度必须是 16 的倍数")
    if padding == "pkcs7" and decrypt and out:
        cut = out[-1]
        if 1 <= cut <= 16 and out[-cut:] == bytes([cut]) * cut:
            out = out[:-cut]
    return out


def pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    return data + bytes([pad]) * pad


# ------------------------------------------------------------ LZString ----

_KEY_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
_KEY_URI = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+-$"
_REV_B64 = {c: i for i, c in enumerate(_KEY_B64)}
_REV_URI = {c: i for i, c in enumerate(_KEY_URI)}


def _utf16_units(text: str) -> list[int]:
    raw = text.encode("utf-16-le", "surrogatepass")
    return [raw[i] | (raw[i + 1] << 8) for i in range(0, len(raw), 2)]


def _lz_compress(text: str, bits_per_char: int, char_fn) -> str:
    units = _utf16_units(text)
    dictionary: dict[tuple, int] = {}
    create: set[tuple] = set()
    w: list[int] = []
    enlarge_in = 2
    dict_size = 3
    num_bits = 2
    data: list[str] = []
    value = 0
    position = 0

    def write_bit(bit: int) -> None:
        nonlocal value, position
        value = (value << 1) | (1 if bit else 0)
        if position == bits_per_char - 1:
            position = 0
            data.append(char_fn(value))
            value = 0
        else:
            position += 1

    def write_bits(number: int, count: int) -> None:
        for _ in range(count):
            write_bit(number & 1)
            number >>= 1

    def emit_word() -> None:
        nonlocal enlarge_in, num_bits
        first = w[0]
        if tuple(w) in create:
            if first < 256:
                write_bits(0, num_bits)
                write_bits(first, 8)
            else:
                write_bits(1, num_bits)
                write_bits(first, 16)
            create.discard(tuple(w))
            enlarge_in -= 1
            if enlarge_in == 0:
                enlarge_in = 1 << num_bits
                num_bits += 1
        else:
            write_bits(dictionary[tuple(w)], num_bits)
        enlarge_in -= 1
        if enlarge_in == 0:
            enlarge_in = 1 << num_bits
            num_bits += 1

    for unit in units:
        single = (unit,)
        if single not in dictionary:
            dictionary[single] = dict_size
            dict_size += 1
            create.add(single)
        combined = w + [unit]
        key = tuple(combined)
        if key in dictionary:
            w = combined
            continue
        if tuple(w) in create:
            emit_word()
        else:
            write_bits(dictionary[tuple(w)], num_bits)
            enlarge_in -= 1
            if enlarge_in == 0:
                enlarge_in = 1 << num_bits
                num_bits += 1
        dictionary[key] = dict_size
        dict_size += 1
        w = [unit]
    if w:
        emit_word()
    write_bits(2, num_bits)
    while True:
        value <<= 1
        if position == bits_per_char - 1:
            data.append(char_fn(value))
            break
        position += 1
    return "".join(data)


def _lz_decompress(length: int, reset_value: int, get_next_value) -> str | None:
    dictionary: list[str] = [str(i) for i in range(3)]
    enlarge_in = 4
    dict_size = 4
    num_bits = 3
    result: list[str] = []
    state = {"val": get_next_value(0), "position": reset_value, "index": 1}

    def read_bits(count: int) -> int:
        bits = 0
        power = 1
        while power != (1 << count):
            resb = state["val"] & state["position"]
            state["position"] >>= 1
            if state["position"] == 0:
                state["position"] = reset_value
                state["val"] = get_next_value(state["index"])
                state["index"] += 1
            bits |= (1 if resb > 0 else 0) * power
            power <<= 1
        return bits

    first = read_bits(2)
    if first == 0:
        char = chr(read_bits(8))
    elif first == 1:
        char = chr(read_bits(16))
    else:
        return ""
    dictionary.append(char)
    w = char
    result.append(char)
    while True:
        if state["index"] > length:
            return None
        code = read_bits(num_bits)
        if code == 0:
            index = dict_size
            dictionary.append(chr(read_bits(8)))
            dict_size += 1
            code = index
            enlarge_in -= 1
        elif code == 1:
            index = dict_size
            dictionary.append(chr(read_bits(16)))
            dict_size += 1
            code = index
            enlarge_in -= 1
        elif code == 2:
            return "".join(result)
        if enlarge_in == 0:
            enlarge_in = 1 << num_bits
            num_bits += 1
        if 0 <= code < len(dictionary) and dictionary[code]:
            entry = dictionary[code]
        elif code == dict_size:
            entry = w + w[0]
        else:
            return None
        result.append(entry)
        dictionary.append(w + entry[0])
        dict_size += 1
        enlarge_in -= 1
        w = entry
        if enlarge_in == 0:
            enlarge_in = 1 << num_bits
            num_bits += 1


def lzstring(text: str, codec: str = "base64", mode: str = "decompress") -> str | None:
    """LZString 编解码：base64 / uri / utf16 / raw。"""
    codec = str(codec or "base64").lower()
    decoding = str(mode or "decompress").lower().startswith("decompress")
    if decoding:
        raw = str(text or "")
        if raw == "":
            return None
        if codec in ("base64", "b64"):
            return _lz_decompress(len(raw), 32, lambda i: _REV_B64.get(raw[i], 0))
        if codec in ("uri", "uricomponent", "encodeduricomponent"):
            raw = raw.replace(" ", "+")
            return _lz_decompress(len(raw), 32, lambda i: _REV_URI.get(raw[i], 0))
        if codec == "utf16":
            return _lz_decompress(len(raw), 16384, lambda i: max(0, ord(raw[i]) - 32))
        return _lz_decompress(len(raw), 32768, lambda i: ord(raw[i]) if i < len(raw) else 0)
    if codec in ("base64", "b64"):
        result = _lz_compress(str(text), 6, lambda a: _KEY_B64[a])
        return result + "=" * (-len(result) % 4)
    if codec in ("uri", "uricomponent", "encodeduricomponent"):
        return _lz_compress(str(text), 6, lambda a: _KEY_URI[a])
    if codec == "utf16":
        return _lz_compress(str(text), 15, lambda a: chr(a + 32)) + " "
    return _lz_compress(str(text), 16, lambda a: chr(a))


# ------------------------------------------------------------ JS 解包 ----


_PACKER = re.compile(
    r"(?:eval)?\(function\(p,a,c,k,e,[dr]\)\{[\s\S]*?\}\((['\"])([\s\S]*?)\1,(\d+),(\d+),\1([\s\S]*?)\1\.split\(\1\|\1\)",
    re.S,
)


def _packer_index(value: int, radix: int) -> str:
    """把十进制下标转成 packer 使用的进制字符串（与 JS 的 e(c) 一致）。"""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if value <= 0:
        return alphabet[0]
    out = ""
    while value:
        out = alphabet[value % radix] + out
        value //= radix
    return out


def unpack_js(code: str) -> str:
    """还原 Dean Edwards packer 压缩的 JS（dm5 等站点用它包裹图片列表）。

    只做字符串层面的字典替换，不执行任何脚本；无法识别时返回空串。
    """
    text = str(code or "")
    match = _PACKER.search(text)
    if not match:
        return ""
    payload, radix, count, words = match.group(2), int(match.group(3)) or 62, int(match.group(4)), match.group(5)
    table = words.split("|")
    mapping: dict[str, str] = {}
    for index in range(count - 1, -1, -1):
        key = _packer_index(index, radix)
        word = table[index] if index < len(table) and table[index] else key
        mapping[key] = word
    unpacked = re.sub(r"\b\w+\b", lambda m: mapping.get(m.group(0), m.group(0)), payload)
    # packer 内部字符串用 \' 转义，还原成真实引号便于后续正则
    return unpacked.replace("\\'", "'").replace('\\"', '"')


# ------------------------------------------------------------ 统一入口 ----

_HASH_ALGOS = {"md5", "sha1", "sha224", "sha256", "sha384", "sha512", "blake2b", "blake2s", "sm3"}


def apply_crypto(value: Any, spec: dict) -> Any:
    """crypto 算子统一入口：spec 含 mode/codec/input/output/key/iv 等。"""
    mode = str(spec.get("mode") or "decode").lower()
    codec = str(spec.get("codec") or "base64").lower()
    data = to_bytes(value, spec.get("input"))
    if mode in ("hash", "digest"):
        algo = str(spec.get("algo") or codec or "md5").lower()
        if algo not in _HASH_ALGOS:
            raise ScriptError("不支持的哈希算法：" + algo)
        digest = hashlib.new(algo, data).digest()
        return from_bytes(digest, spec.get("output") or "hex")
    if codec in ("base64", "b64", "base64url"):
        urlsafe = codec == "base64url" or bool(spec.get("urlsafe"))
        if mode in ("decode", "decompress"):
            raw = str(value).strip()
            if urlsafe:
                raw = raw.replace("-", "+").replace("_", "/")
            packed = base64.b64decode(raw + "=" * (-len(raw) % 4))
            if spec.get("stripNonBase64"):
                packed = base64.b64decode(
                    "".join(c for c in raw if c.isalnum() or c in "+/=" ) + "=" * (-len(raw) % 4))
            return from_bytes(packed, spec.get("output"))
        return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=") if urlsafe \
            else base64.b64encode(data).decode("ascii")
    if codec == "hex":
        if mode in ("encode", "compress"):
            return data.hex()
        packed = bytes.fromhex(str(value).replace(" ", "").replace("0x", ""))
        return from_bytes(packed, spec.get("output"))
    if codec == "xor":
        key = to_bytes(spec.get("key") or "", spec.get("keyInput") or "text")
        if not key:
            raise ScriptError("XOR 需要 key")
        result = bytes(b ^ key[i % len(key)] for i, b in enumerate(data))
        return from_bytes(result, spec.get("output"))
    if codec == "aes":
        key = to_bytes(spec.get("key") or "", spec.get("keyInput") or "hex")
        iv_spec = spec.get("iv")
        iv = to_bytes(iv_spec, spec.get("ivInput") or "hex") if iv_spec else None
        cipher_mode = str(spec.get("cipherMode") or "cbc")
        decrypting = mode in ("decode", "decrypt", "decompress")
        padding = str(spec.get("padding") or "pkcs7")
        if not decrypting and padding == "pkcs7":
            data = pkcs7_pad(data)
        result = aes_crypt(data, key, mode=cipher_mode, iv=iv,
                           decrypt=decrypting, padding=padding)
        return from_bytes(result, spec.get("output"))
    raise ScriptError("不支持的编解码：" + codec)


def apply_compress(value: Any, spec: dict) -> Any:
    """compress 算子统一入口：gzip/zlib/bz2/lzma/lzstring。"""
    codec = str(spec.get("codec") or "gzip").lower()
    decoding = str(spec.get("mode") or "decompress").lower().startswith("decompress")
    if codec == "lzstring":
        variant = str(spec.get("variant") or "base64")
        return lzstring(str(value), variant, "decompress" if decoding else "compress")
    raw = to_bytes(value, spec.get("input"))
    if codec in ("gzip", "zlib", "deflate", "bz2", "lzma"):
        if decoding:
            plain = {
                "gzip": gzip.decompress, "zlib": zlib.decompress,
                "deflate": lambda b: zlib.decompress(b, -zlib.MAX_WBITS),
                "bz2": bz2.decompress, "lzma": lzma.decompress,
            }[codec](raw)
        else:
            plain = {
                "gzip": gzip.compress, "zlib": zlib.compress,
                "deflate": lambda b: (lambda c: c.compress(b) + c.flush())(
                    zlib.compressobj(wbits=-zlib.MAX_WBITS)),
                "bz2": bz2.compress, "lzma": lzma.compress,
            }[codec](raw)
        return from_bytes(plain, spec.get("output"))
    raise ScriptError("不支持的压缩格式：" + codec)
