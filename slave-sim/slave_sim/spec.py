"""协议定义（protocol.yaml）的数据模型、加载与校验。

设计目标：一份 YAML 能把「帧格式 + 命令表 + 请求/响应字段」表达清楚，
既能由文档解析器自动生成草稿，也能手写微调。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .crc import ALGORITHMS, checksum_size, parse_hex

TYPE_ALIASES = {
    "uint8": "u8", "byte": "u8", "uint": "u8",
    "uint16": "u16", "word": "u16", "ushort": "u16",
    "uint32": "u32", "dword": "u32", "ulong": "u32",
    "uint64": "u64",
    "int8": "i8", "int16": "i16", "int32": "i32", "int64": "i64",
    "raw": "bytes", "blob": "bytes", "bin": "bytes",
    "string": "ascii", "str": "ascii", "text": "ascii",
}

INT_SIZES = {"u8": 1, "u16": 2, "u32": 4, "u64": 8,
             "i8": 1, "i16": 2, "i32": 4, "i64": 8}


class SpecError(ValueError):
    """协议定义不合法。"""


@dataclass
class FieldDef:
    name: str
    type: str = "bytes"
    endian: str | None = None
    length: int | None = None
    length_expr: str | None = None
    count: int | None = None
    count_expr: str | None = None
    default: Any = None
    pad: str | None = None      # zero | space，定长字段的填充字节
    desc: str = ""

    @property
    def kind(self) -> str:
        return TYPE_ALIASES.get(self.type, self.type)

    @property
    def is_repeated(self) -> bool:
        """标量类型带 count 时表示数组，例如 u16 数组。"""
        return self.kind in INT_SIZES and (self.count is not None or self.count_expr is not None)


@dataclass
class Layout:
    offset: int
    size: int
    endian: str = "big"


@dataclass
class LengthLayout(Layout):
    # data: 值=数据域长度; after_length: 值=长度域之后的字节数; full_frame: 值=整帧长度
    includes: str = "after_length"
    relative_to: str = "frame_start"


@dataclass
class ChecksumSpec:
    type: str = "none"
    endian: str | None = None
    # header_to_end | data_only | cmd_to_end | after_length
    covers: str = "header_to_end"

    @property
    def size(self) -> int:
        return checksum_size(self.type)


@dataclass
class FrameSpec:
    header: bytes = b""
    tail: bytes = b""
    delimiter: bytes | None = None
    delimiter_strip: bool = True
    send_delimiter: bool = True
    address: Layout | None = None
    length: LengthLayout | None = None
    command: Layout = field(default_factory=lambda: Layout(offset=1, size=1))
    checksum: ChecksumSpec = field(default_factory=ChecksumSpec)
    max_frame: int = 4096
    strict_checksum: bool = False

    @property
    def min_frame_size(self) -> int:
        size = len(self.header) + self.command.size + self.checksum.size + len(self.tail)
        if self.address:
            size += self.address.size
        if self.length:
            size += self.length.size
        return size


@dataclass
class CommandDef:
    code: int
    name: str = ""
    request: list[FieldDef] = field(default_factory=list)
    response: list[FieldDef] = field(default_factory=list)
    desc: str = ""


@dataclass
class Spec:
    name: str
    frame: FrameSpec
    commands: list[CommandDef] = field(default_factory=list)
    transport: dict[str, Any] = field(default_factory=dict)
    # 未匹配命令时的行为: ignore（不回） | error（回错误帧）
    unknown_action: str = "ignore"
    unknown_error_code: int = 1
    unknown_code_mask: int = 0x80
    accept_addresses: list[int] = field(default_factory=list)
    source: str = ""

    def find_command(self, code: int) -> CommandDef | None:
        for cmd in self.commands:
            if cmd.code == code:
                return cmd
        return None

    @property
    def is_stream(self) -> bool:
        """串口/TCP 这类字节流是否具备切帧能力。"""
        return bool(self.frame.delimiter) or self.frame.length is not None or bool(self.frame.tail)


# ---------------------------------------------------------------- 加载


def _as_int(value: Any, what: str) -> int:
    if isinstance(value, bool):
        raise SpecError(f"{what} 不能是布尔值")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip().lower().replace("h", "0x") if value.strip().lower().endswith("h") else value.strip()
        try:
            return int(text, 0)
        except ValueError as exc:
            raise SpecError(f"{what} 不是合法整数: {value!r}") from exc
    raise SpecError(f"{what} 不是合法整数: {value!r}")


def _field(raw: dict) -> FieldDef:
    if not isinstance(raw, dict):
        raise SpecError(f"字段定义必须是映射: {raw!r}")
    name = str(raw.get("name") or raw.get("字段") or "").strip()
    if not name:
        raise SpecError(f"字段缺少 name: {raw!r}")
    ftype = str(raw.get("type") or "bytes")
    length = raw.get("length")
    if isinstance(length, str) and not length.isdigit():
        length_expr, length = length, None
    else:
        length = int(length) if length is not None else None
        length_expr = raw.get("length_expr") or raw.get("len")
    count = raw.get("count")
    if isinstance(count, str) and not count.isdigit():
        count_expr, count = count, None
    else:
        count = int(count) if count is not None else None
        count_expr = raw.get("count_expr")
    return FieldDef(
        name=name,
        type=ftype,
        endian=raw.get("endian"),
        length=length,
        length_expr=length_expr,
        count=count,
        count_expr=count_expr,
        default=raw.get("default"),
        pad=raw.get("pad"),
        desc=str(raw.get("desc") or ""),
    )


def _layout(raw: Any, what: str, default_size: int = 1) -> Layout:
    if isinstance(raw, int):
        return Layout(offset=raw, size=default_size)
    if not isinstance(raw, dict):
        raise SpecError(f"{what} 定义非法: {raw!r}")
    return Layout(
        offset=_as_int(raw.get("offset", 0), f"{what}.offset"),
        size=_as_int(raw.get("size", default_size), f"{what}.size"),
        endian=str(raw.get("endian", "big")).lower(),
    )


def _frame(raw: dict) -> FrameSpec:
    cs_raw = raw.get("checksum") or {}
    if isinstance(cs_raw, str):
        cs_raw = {"type": cs_raw}
    cs = ChecksumSpec(
        type=str(cs_raw.get("type", "none")).lower(),
        endian=(str(cs_raw["endian"]).lower() if cs_raw.get("endian") else None),
        covers=str(cs_raw.get("covers", "header_to_end")),
    )
    if cs.type not in ("none", "") and cs.type not in ALGORITHMS:
        raise SpecError(f"checksum.type 不支持: {cs.type}")

    length_raw = raw.get("length")
    length = None
    if length_raw:
        base = _layout(length_raw, "frame.length", default_size=2)
        length = LengthLayout(
            offset=base.offset, size=base.size, endian=base.endian,
            includes=str(length_raw.get("includes", "after_length")),
            relative_to=str(length_raw.get("relative_to", "frame_start")),
        )

    delim = raw.get("delimiter")
    return FrameSpec(
        header=parse_hex(raw.get("header", "")) if isinstance(raw.get("header"), str) else bytes(raw.get("header") or b""),
        tail=parse_hex(raw.get("tail", "")) if isinstance(raw.get("tail"), str) else bytes(raw.get("tail") or b""),
        delimiter=parse_hex(delim) if delim else None,
        delimiter_strip=bool(raw.get("delimiter_strip", True)),
        send_delimiter=bool(raw.get("send_delimiter", True)),
        address=_layout(raw["address"], "frame.address") if raw.get("address") else None,
        length=length,
        command=_layout(raw.get("command", {"offset": 1, "size": 1}), "frame.command"),
        checksum=cs,
        max_frame=int(raw.get("max_frame", 4096)),
        strict_checksum=bool(raw.get("strict_checksum", False)),
    )


def _command(raw: dict, index: int) -> CommandDef:
    if "code" not in raw:
        raise SpecError(f"第 {index + 1} 个命令缺少 code")
    req = raw.get("request") or {}
    res = raw.get("response") or {}
    return CommandDef(
        code=_as_int(raw["code"], f"commands[{index}].code"),
        name=str(raw.get("name") or ""),
        desc=str(raw.get("desc") or ""),
        request=[_field(f) for f in (req.get("fields") if isinstance(req, dict) else req) or []],
        response=[_field(f) for f in (res.get("fields") if isinstance(res, dict) else res) or []],
    )


def parse_spec(data: dict, source: str = "") -> Spec:
    if not isinstance(data, dict):
        raise SpecError("协议文件顶层必须是映射")
    if "frame" not in data:
        raise SpecError("协议缺少 frame 段")
    unknown = data.get("unknown_command") or {}
    spec = Spec(
        name=str(data.get("name") or Path(source).stem or "simulator"),
        frame=_frame(data["frame"]),
        commands=[_command(c, i) for i, c in enumerate(data.get("commands") or [])],
        transport=data.get("transport") or {},
        unknown_action=str(unknown.get("action", "ignore")),
        unknown_error_code=_as_int(unknown.get("error_code", 1), "unknown_command.error_code"),
        unknown_code_mask=_as_int(unknown.get("code_mask", 0x80), "unknown_command.code_mask"),
        accept_addresses=[_as_int(a, "accept_addresses[]") for a in (data.get("accept_addresses") or [])],
        source=source,
    )
    validate(spec)
    return spec


def load_spec(path: str | Path) -> Spec:
    p = Path(path)
    with p.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return parse_spec(data or {}, source=str(p))


def validate(spec: Spec) -> None:
    problems: list[str] = []
    f = spec.frame
    total_min = len(f.header) + f.command.offset + f.command.size
    if f.address and f.address.offset + f.address.size > f.max_frame:
        problems.append("frame.address 越界")
    if f.length:
        if f.length.size not in (1, 2, 4):
            problems.append("frame.length.size 只能是 1/2/4")
        if f.length.relative_to not in ("frame_start", "after_header"):
            problems.append("frame.length.relative_to 只能是 frame_start / after_header")
        if f.length.includes not in ("data", "after_length", "full_frame"):
            problems.append("frame.length.includes 只能是 data / after_length / full_frame")
        length_start = len(f.header) + f.length.offset if f.length.relative_to == "after_header" else f.length.offset
        if length_start < 0 or length_start + f.length.size > f.max_frame:
            problems.append("frame.length 偏移越界")
        if length_start + f.length.size > f.command.offset:
            problems.append("frame.length 必须整体位于 frame.command 之前（数据域按「命令字之后」解析）")
    if f.address and f.address.offset + f.address.size > f.command.offset:
        problems.append("frame.address 必须整体位于 frame.command 之前")
    if f.length is None and not f.delimiter and not f.tail:
        problems.append("流式传输需要 frame.length / frame.delimiter / frame.tail 之一才能切帧")
    if f.command.endian not in ("big", "little"):
        problems.append("frame.command.endian 只能是 big / little")
    codes = [c.code for c in spec.commands]
    dup = {c for c in codes if codes.count(c) > 1}
    if dup:
        problems.append(f"命令码重复: {sorted(hex(c) for c in dup)}")
    if spec.unknown_action not in ("ignore", "error"):
        problems.append("unknown_command.action 只能是 ignore / error")
    for cmd in spec.commands:
        for fd in cmd.request + cmd.response:
            if fd.kind not in INT_SIZES and fd.kind not in ("bytes", "ascii"):
                problems.append(f"命令 {cmd.code:#04x} 字段 {fd.name} 类型不支持: {fd.type}")
            if fd.endian and fd.endian not in ("big", "little"):
                problems.append(f"命令 {cmd.code:#04x} 字段 {fd.name} 的 endian 只能是 big / little")
    if problems:
        raise SpecError("协议定义有问题:\n  - " + "\n  - ".join(problems))


def dump_yaml(data: dict, header_comment: str = "") -> str:
    body = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return (header_comment.rstrip() + "\n\n" if header_comment.strip() else "") + body
