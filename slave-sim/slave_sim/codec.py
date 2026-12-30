"""帧编解码：按协议定义组帧、拆帧、解析请求字段、构造响应字段。"""
from __future__ import annotations

import ast
import operator
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .crc import ALGORITHMS, DEFAULT_CHECKSUM_ENDIAN, checksum_size, parse_hex, to_hex
from .spec import FieldDef, FrameSpec, INT_SIZES, Spec, SpecError


class FrameError(ValueError):
    """帧不符合协议定义。"""


# ---------------------------------------------------------------- 表达式

_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.floordiv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
    ast.LShift: operator.lshift, ast.RShift: operator.rshift,
    ast.BitAnd: operator.and_, ast.BitOr: operator.or_, ast.BitXor: operator.xor,
}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert}


def eval_expr(expr: str, ctx: dict[str, Any]) -> int:
    """只允许算术与位运算，禁止函数调用与属性访问。"""
    try:
        tree = ast.parse(str(expr).strip(), mode="eval")
    except SyntaxError as exc:
        raise FrameError(f"表达式语法错误: {expr!r}") from exc

    def walk(node: ast.AST) -> int:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, int):
                raise FrameError(f"表达式只支持整数常量: {expr!r}")
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in ctx:
                raise FrameError(f"表达式引用未知变量: {node.id}")
            value = ctx[node.id]
            if isinstance(value, bool) or not isinstance(value, int):
                raise FrameError(f"表达式变量 {node.id} 不是整数")
            return value
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            return _BINOPS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return _UNARY[type(node.op)](walk(node.operand))
        raise FrameError(f"表达式包含不允许的语法: {expr!r}")

    return walk(tree)


# ---------------------------------------------------------------- 字段编解码


def _endian(field: FieldDef, default: str = "big") -> str:
    return (field.endian or default).lower()


def _field_count(fd: FieldDef, ctx: dict[str, Any]) -> int | None:
    if fd.count is not None:
        return fd.count
    if fd.count_expr:
        return eval_expr(fd.count_expr, ctx)
    return None


def _encode_int(value: Any, size: int, endian: str, signed: bool = False) -> bytes:
    if value is None:
        value = 0
    if isinstance(value, str):
        value = int(value, 0)
    try:
        return int(value).to_bytes(size, endian, signed=signed)
    except (OverflowError, ValueError) as exc:
        raise FrameError(f"数值 {value!r} 无法放入 {size} 字节({endian}, signed={signed})") from exc


def to_bytes_value(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lower().startswith("0x") or " " in text or \
                (text and all(c in "0123456789abcdefABCDEF" for c in text) and len(text) % 2 == 0):
            return parse_hex(text)
        return text.encode("utf-8")
    if isinstance(value, (list, tuple)):
        return bytes(int(v) & 0xFF for v in value)
    if isinstance(value, int):
        return bytes([value & 0xFF])
    raise FrameError(f"无法转换为字节: {value!r}")


def _pad_byte(fd: FieldDef, default: str) -> bytes:
    pad = (fd.pad or default).lower()
    return b" " if pad == "space" else b"\x00"


def encode_fields(
    fields: Iterable[FieldDef],
    resolve: Callable[[FieldDef], Any],
    ctx: dict[str, Any] | None = None,
) -> bytes:
    """按字段定义编码数据域；resolve(field) 给出每个字段的值。"""
    ctx = {} if ctx is None else ctx
    out = bytearray()
    for fd in fields:
        value = resolve(fd)
        kind = fd.kind
        if kind in INT_SIZES:
            size = INT_SIZES[kind]
            signed = kind.startswith("i")
            count = _field_count(fd, ctx)
            if count is None:
                if isinstance(value, (list, tuple)) and len(value) == 1:
                    value = value[0]
                out += _encode_int(value, size, _endian(fd), signed)
                ctx.setdefault(fd.name, value if not isinstance(value, str) else int(value))
            else:
                values = list(value) if isinstance(value, (list, tuple, bytes, bytearray)) else [value] * count
                if len(values) != count:
                    raise FrameError(f"字段 {fd.name} 需要 {count} 个元素，实际 {len(values)}")
                for item in values:
                    out += _encode_int(item, size, _endian(fd), signed)
                ctx.setdefault(fd.name, [int(v) for v in values])
        elif kind == "bytes":
            raw = to_bytes_value(value)
            expect = fd.length
            if expect is None and fd.length_expr:
                expect = eval_expr(fd.length_expr, ctx)
            if expect is not None:
                if len(raw) > expect:
                    raise FrameError(f"字段 {fd.name} 超出长度 {expect}（实际 {len(raw)}）")
                raw = raw.ljust(expect, _pad_byte(fd, "zero"))
            out += raw
            ctx.setdefault(fd.name, raw)
        elif kind == "ascii":
            raw = ("" if value is None else str(value)).encode("utf-8")
            expect = fd.length
            if expect is None and fd.length_expr:
                expect = eval_expr(fd.length_expr, ctx)
            if expect is not None:
                raw = raw[:expect].ljust(expect, _pad_byte(fd, "space"))
            out += raw
            ctx.setdefault(fd.name, raw.rstrip(b"\x00 ").decode("utf-8", "replace"))
        else:
            raise FrameError(f"字段 {fd.name} 类型不支持: {fd.type}")
    return bytes(out)


def decode_fields(
    fields: Iterable[FieldDef],
    data: bytes,
    ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按字段定义解析数据域；数据不足时抛 FrameError。"""
    base = {} if ctx is None else dict(ctx)
    out: dict[str, Any] = {}
    pos = 0
    for fd in fields:
        kind = fd.kind
        if kind in INT_SIZES:
            size = INT_SIZES[kind]
            signed = kind.startswith("i")
            count = _field_count(fd, {**base, **out})
            need = size * (count if count is not None else 1)
            if pos + need > len(data):
                raise FrameError(f"字段 {fd.name} 数据不足（需要 {need} 字节）")
            if count is None:
                value = int.from_bytes(data[pos:pos + size], _endian(fd), signed=signed)
            else:
                value = [int.from_bytes(data[pos + i * size:pos + (i + 1) * size], _endian(fd), signed=signed)
                         for i in range(count)]
            pos += need
            out[fd.name] = value
        elif kind in ("bytes", "ascii"):
            length = fd.length
            if length is None and fd.length_expr:
                length = eval_expr(fd.length_expr, {**base, **out})
            if length is None:
                length = len(data) - pos
            if pos + length > len(data):
                raise FrameError(f"字段 {fd.name} 数据不足（需要 {length} 字节）")
            chunk = data[pos:pos + length]
            pos += length
            out[fd.name] = chunk if kind == "bytes" else chunk.decode("utf-8", "replace").rstrip("\x00")
        else:
            raise FrameError(f"字段 {fd.name} 类型不支持: {fd.type}")
    return out


# ---------------------------------------------------------------- 组帧


def _cs_endian(spec: FrameSpec) -> str:
    return spec.checksum.endian or DEFAULT_CHECKSUM_ENDIAN.get(spec.checksum.type, "big")


def length_field_start(spec: Spec) -> int:
    f = spec.frame
    if f.length is None:
        raise FrameError("协议未定义 frame.length")
    if f.length.relative_to == "after_header":
        return len(f.header) + f.length.offset
    return f.length.offset


def compute_checksum_by(name: str, region: bytes, endian: str) -> bytes:
    size = checksum_size(name)
    if not size:
        return b""
    return ALGORITHMS[name](region).to_bytes(size, endian)


def checksum_region(spec: Spec, buf: bytes, cs_start: int, data_start: int) -> bytes:
    covers = spec.frame.checksum.covers
    cmd_start = spec.frame.command.offset
    after_len = 0
    if spec.frame.length is not None:
        after_len = length_field_start(spec) + spec.frame.length.size
    if covers == "data_only":
        return buf[data_start:cs_start]
    if covers == "cmd_to_end":
        return buf[cmd_start:cs_start]
    if covers == "after_length":
        return buf[after_len:cs_start]
    if covers == "header_to_end":
        return buf[0:cs_start]
    raise FrameError(f"checksum.covers 不支持: {covers}")


def encode_frame(spec: Spec, command: int, data: bytes = b"", address: int | None = None) -> bytes:
    f = spec.frame
    cmd_start = f.command.offset
    data_start = cmd_start + f.command.size
    total = data_start + len(data) + f.checksum.size + len(f.tail)
    trailer = f.delimiter if (f.delimiter and f.send_delimiter) else b""
    if total + len(trailer) > f.max_frame:
        raise FrameError(f"响应帧 {total + len(trailer)} 字节超过 max_frame={f.max_frame}")
    if len(f.header) > cmd_start:
        raise FrameError("帧头长度与命令字偏移冲突")

    buf = bytearray(total)
    buf[0:len(f.header)] = f.header
    if f.address and address is not None:
        buf[f.address.offset:f.address.offset + f.address.size] = _encode_int(
            address, f.address.size, f.address.endian)
    buf[cmd_start:cmd_start + f.command.size] = _encode_int(
        command, f.command.size, f.command.endian)
    buf[data_start:data_start + len(data)] = data

    if f.length is not None:
        len_start = length_field_start(spec)
        if f.length.includes == "full_frame":
            value = total
        elif f.length.includes == "data":
            value = len(data)
        else:
            value = total - (len_start + f.length.size)
        buf[len_start:len_start + f.length.size] = _encode_int(
            value, f.length.size, f.length.endian)

    cs_start = total - len(f.tail) - f.checksum.size
    if f.checksum.size:
        region = checksum_region(spec, bytes(buf), cs_start, data_start)
        buf[cs_start:cs_start + f.checksum.size] = compute_checksum_by(
            f.checksum.type, region, _cs_endian(f))
    if f.tail:
        buf[total - len(f.tail):] = f.tail
    return bytes(buf) + trailer


@dataclass
class DecodedFrame:
    raw: bytes
    command: int | None
    address: int | None
    data: bytes
    checksum_ok: bool = True
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and self.checksum_ok

    def describe(self) -> str:
        parts = [f"cmd={self.command:#04x}" if self.command is not None else "cmd=?"]
        if self.address is not None:
            parts.append(f"addr={self.address:#04x}")
        parts.append(f"data={to_hex(self.data)}" if self.data else "data=(空)")
        if not self.checksum_ok:
            parts.append("校验失败")
        if self.error:
            parts.append(self.error)
        return " ".join(parts)


def decode_frame(spec: Spec, frame: bytes) -> DecodedFrame:
    f = spec.frame
    if f.delimiter and f.delimiter_strip and frame.endswith(f.delimiter):
        frame = frame[:-len(f.delimiter)]
    if len(frame) < f.min_frame_size:
        return DecodedFrame(frame, None, None, b"", False, f"帧过短({len(frame)}字节)")
    if f.header and not frame.startswith(f.header):
        return DecodedFrame(frame, None, None, b"", False, "帧头不匹配")
    if f.tail and not frame.endswith(f.tail):
        return DecodedFrame(frame, None, None, b"", False, "帧尾不匹配")

    cs_start = len(frame) - len(f.tail) - f.checksum.size
    cmd_start = f.command.offset
    data_start = cmd_start + f.command.size
    if data_start > cs_start:
        return DecodedFrame(frame, None, None, b"", False, "命令字与校验域重叠")

    command = int.from_bytes(frame[cmd_start:data_start], f.command.endian)
    address = None
    if f.address:
        address = int.from_bytes(frame[f.address.offset:f.address.offset + f.address.size], f.address.endian)
    data = frame[data_start:cs_start]

    checksum_ok = True
    if f.checksum.size:
        region = checksum_region(spec, frame, cs_start, data_start)
        expect = compute_checksum_by(f.checksum.type, region, _cs_endian(f))
        checksum_ok = frame[cs_start:cs_start + f.checksum.size] == expect
    return DecodedFrame(frame, command, address, data, checksum_ok)


# ---------------------------------------------------------------- 拆帧


class FrameSplitter:
    """从字节流里切出完整帧，供串口 / TCP 使用。"""

    def __init__(self, spec: Spec):
        self.spec = spec
        self.f = spec.frame
        if not spec.is_stream:
            raise SpecError("流式传输缺少切帧依据（length / delimiter / tail）")

    def feed(self, buf: bytearray) -> list[bytes]:
        frames: list[bytes] = []
        while True:
            frame, consumed = self._next(bytes(buf))
            if frame is None:
                if consumed:
                    del buf[:consumed]
                    continue
                break
            frames.append(frame)
            del buf[:consumed]
        return frames

    def _next(self, buf: bytes) -> tuple[bytes | None, int]:
        f = self.f
        start = 0
        if f.header:
            idx = buf.find(f.header)
            if idx < 0:
                keep = len(f.header) - 1
                return None, max(0, len(buf) - keep)
            start = idx
        view = buf[start:]
        if len(view) < self.spec.frame.min_frame_size:
            return None, start

        if f.delimiter:
            idx = view.find(f.delimiter)
            if idx < 0:
                if len(view) > f.max_frame:
                    return None, start + 1
                return None, start
            end = idx if f.delimiter_strip else idx + len(f.delimiter)
            return view[:end], start + end

        if f.length is not None:
            len_start = length_field_start(self.spec)
            if len_start < 0 or len_start + f.length.size > len(view):
                return None, start
            value = int.from_bytes(view[len_start:len_start + f.length.size], f.length.endian)
            if f.length.includes == "full_frame":
                total = value
            elif f.length.includes == "data":
                total = len_start + f.length.size + self.spec.frame.command.size + value \
                    + f.checksum.size + len(f.tail)
            else:
                total = len_start + f.length.size + value
            if total < self.spec.frame.min_frame_size or total > f.max_frame:
                return None, start + 1
            if len(view) < total:
                return None, start
            return view[:total], start + total

        if f.tail:
            first = len(f.header) + (self.spec.frame.command.offset - len(f.header)) + 1
            idx = view.find(f.tail, max(0, first))
            if idx < 0:
                if len(view) > f.max_frame:
                    return None, start + 1
                return None, start
            end = idx + len(f.tail)
            return view[:end], start + end
        return None, start
