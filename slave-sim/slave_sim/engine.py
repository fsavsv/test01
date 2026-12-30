"""应答引擎：请求帧 -> 响应帧。

回复内容来自两层配置：
  1. replies.yaml 的 default（兜底默认回复）
  2. replies.yaml 的 commands.<命令码>（按命令覆盖，支持热加载）
未命中任何字段值时，默认回显请求中的同名字段，再退到协议里字段的 default。
"""
from __future__ import annotations

import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .codec import (
    DecodedFrame,
    FrameError,
    decode_fields,
    decode_frame,
    encode_fields,
    encode_frame,
    eval_expr,
    to_bytes_value,
)
from .crc import to_hex
from .spec import CommandDef, FieldDef, Spec

_TOKEN_RE = re.compile(r"^\$([a-zA-Z_][\w]*)\((.*)\)$")


class ReplyError(ValueError):
    """回复配置无法生成合法帧。"""


@dataclass
class Reply:
    frame: bytes
    delay_ms: int = 0
    source: str = "default"
    note: str = ""


@dataclass
class ReplyConfig:
    """单条命令或全局默认的回复配置。"""

    values: dict[str, Any] = field(default_factory=dict)
    raw: str | None = None
    delay_ms: int = 0
    drop: bool = False


def _command_key(raw: Any) -> int:
    if isinstance(raw, bool):
        raise ReplyError(f"命令码不能是布尔值: {raw!r}")
    if isinstance(raw, int):
        return raw
    text = str(raw).strip().lower()
    try:
        if text.startswith("0x"):
            return int(text, 16)
        return int(text, 0)
    except ValueError:
        try:
            return int(text, 16)
        except ValueError as exc:
            raise ReplyError(f"无法识别的命令码: {raw!r}") from exc


def _parse_reply_config(raw: Any, where: str) -> ReplyConfig:
    if raw is None:
        return ReplyConfig()
    if not isinstance(raw, dict):
        raise ReplyError(f"{where} 必须是映射")
    values = raw.get("values") or raw.get("字段") or {}
    if not isinstance(values, dict):
        raise ReplyError(f"{where}.values 必须是映射")
    raw_hex = raw.get("raw")
    if raw_hex is not None:
        raw_hex = str(raw_hex)
    return ReplyConfig(
        values=dict(values),
        raw=raw_hex,
        delay_ms=int(raw.get("delay_ms", 0) or 0),
        drop=bool(raw.get("drop", False)),
    )


class Engine:
    def __init__(self, spec: Spec, replies_path: str | Path | None = None,
                 logger: logging.Logger | None = None):
        self.spec = spec
        self.log = logger or logging.getLogger("slave_sim")
        self.replies_path = Path(replies_path) if replies_path else None
        self.default = ReplyConfig()
        self.commands: dict[int, ReplyConfig] = {}
        self._mtime: float | None = None
        self.counter = 0
        self.reload(force=True)

    # ------------------------------------------------------------ 配置热加载
    def reload(self, force: bool = False) -> bool:
        """replies.yaml 有变化时重新加载；返回是否发生了加载。"""
        if self.replies_path is None:
            return False
        try:
            mtime = os.stat(self.replies_path).st_mtime
        except FileNotFoundError:
            if self._mtime is not None:
                self.log.warning("回复配置已删除，继续使用上一份配置")
                self._mtime = None
            return False
        if not force and self._mtime is not None and mtime <= self._mtime:
            return False
        try:
            with self.replies_path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
            if not isinstance(data, dict):
                raise ReplyError("回复配置顶层必须是映射")
            default = _parse_reply_config(data.get("default"), "default")
            commands = {_command_key(k): _parse_reply_config(v, f"commands.{k}")
                        for k, v in (data.get("commands") or {}).items()}
        except Exception as exc:  # 配置文件可能是半保存状态，保留旧配置
            self.log.error("回复配置加载失败，继续使用上一份配置: %s", exc)
            return False
        self.default, self.commands = default, commands
        self._mtime = mtime
        self.log.info("已加载回复配置 %s（%d 条命令覆盖）", self.replies_path, len(commands))
        return True

    # ------------------------------------------------------------ 值解析
    def _resolve_token(self, token: str, ctx: dict[str, Any]) -> Any:
        m = _TOKEN_RE.match(token)
        if not m:
            bare = re.match(r"^\$([a-zA-Z_]\w*)$", token)
            if not bare:
                return token
            name, arg = bare.group(1), ""
        else:
            name, arg = m.group(1), m.group(2).strip()
        if name == "echo":
            if arg not in ctx:
                raise ReplyError(f"$echo({arg}) 引用了不存在的字段")
            return ctx[arg]
        if name == "counter":
            return self.counter
        if name in ("now", "timestamp"):
            return int(time.time())
        if name in ("len", "sizeof"):
            if arg not in ctx:
                raise ReplyError(f"$len({arg}) 引用了不存在的字段")
            return len(ctx[arg])
        if name == "random":
            parts = [p.strip() for p in arg.split(",")]
            if len(parts) != 2:
                raise ReplyError("$random 需要两个参数：$random(0,100)")
            return random.randint(int(parts[0], 0), int(parts[1], 0))
        if name == "expr":
            return eval_expr(arg, ctx)
        if name in ("repeat", "ramp"):
            parts = [p.strip() for p in arg.split(",")]
            if name == "repeat":
                if len(parts) != 2:
                    raise ReplyError("$repeat 需要两个参数：$repeat(count*2, 0x11)")
                n = eval_expr(parts[0], ctx)
                return [eval_expr(parts[1], ctx)] * n
            if len(parts) != 3:
                raise ReplyError("$ramp 需要三个参数：$ramp(count, 0, 1)")
            n, start, step = (eval_expr(p, ctx) for p in parts)
            return [start + i * step for i in range(n)]
        raise ReplyError(f"未知的取值函数 ${name}")

    def _value_for(self, fd: FieldDef, cfg: ReplyConfig, ctx: dict[str, Any]) -> Any:
        for source in (cfg.values, self.default.values):
            if fd.name in source:
                value = source[fd.name]
                if isinstance(value, str) and value.strip().startswith("$"):
                    return self._resolve_token(value.strip(), ctx)
                return value
        if fd.name in ctx:  # 默认回显请求里的同名字段
            return ctx[fd.name]
        if fd.default is not None:
            return fd.default
        return None

    # ------------------------------------------------------------ 请求处理
    def handle(self, frame: bytes) -> Reply | None:
        self.reload()
        decoded = decode_frame(self.spec, frame)
        if decoded.error:
            self.log.warning("丢弃非法帧: %s | %s", to_hex(frame), decoded.error)
            return None
        if not decoded.checksum_ok:
            if self.spec.frame.strict_checksum:
                self.log.warning("校验失败，按 strict_checksum 丢弃: %s", to_hex(frame))
                return None
            self.log.warning("校验失败但仍应答: %s", to_hex(frame))
        if self.spec.accept_addresses and decoded.address not in self.spec.accept_addresses:
            self.log.info("忽略非本站地址 addr=%s: %s",
                          f"{decoded.address:#04x}" if decoded.address is not None else "无", to_hex(frame))
            return None

        return self._respond(decoded)

    def _respond(self, decoded: DecodedFrame) -> Reply | None:
        spec = self.spec
        cmd = spec.find_command(decoded.command) if decoded.command is not None else None
        ctx = self._request_values(cmd, decoded)
        self.counter += 1
        ctx["__counter__"] = self.counter

        cfg = self.commands.get(cmd.code) if cmd else None
        if cmd is None:
            if spec.unknown_action == "error":
                code = (decoded.command or 0) | spec.unknown_code_mask
                data = bytes([spec.unknown_error_code & 0xFF])
                frame = encode_frame(spec, code & 0xFF, data, decoded.address)
                self.log.info("未知命令 %s，按配置回错误帧", f"{decoded.command:#04x}" if decoded.command is not None else "?")
                return Reply(frame, 0, "unknown", "错误应答")
            self.log.info("未知命令 %s，忽略",
                          f"{decoded.command:#04x}" if decoded.command is not None else "?")
            return None

        config = cfg or ReplyConfig()
        delay = config.delay_ms or self.default.delay_ms
        if config.drop or self.default.drop:
            self.log.info("命令 %s(%s) 配置为丢弃，不应答", f"{cmd.code:#04x}", cmd.name or "-")
            return None
        try:
            data = self._build_data(cmd, config, ctx)
        except (FrameError, ReplyError, KeyError) as exc:
            self.log.error("命令 %s(%s) 应答生成失败: %s", f"{cmd.code:#04x}", cmd.name or "-", exc)
            return None
        frame = encode_frame(spec, cmd.code, data, decoded.address)
        return Reply(frame, delay, "override" if cfg else "default")

    def _request_values(self, cmd: CommandDef | None, decoded: DecodedFrame) -> dict[str, Any]:
        if not cmd or not cmd.request:
            return {}
        try:
            values = decode_fields(cmd.request, decoded.data)
        except FrameError as exc:
            self.log.warning("命令 %s 请求字段解析失败: %s", f"{cmd.code:#04x}", exc)
            return {}
        self.log.info("请求字段: %s", ", ".join(f"{k}={v}" for k, v in values.items()))
        return values

    def _build_data(self, cmd: CommandDef, cfg: ReplyConfig, ctx: dict[str, Any]) -> bytes:
        raw = cfg.raw if cfg.raw is not None else self.default.raw
        if raw is not None:
            return to_bytes_value(raw)
        return encode_fields(cmd.response, lambda fd: self._value_for(fd, cfg, ctx), ctx)

    # ------------------------------------------------------------ 展示
    def describe(self) -> str:
        lines = [f"协议: {self.spec.name}  来源: {self.spec.source or '-'}"]
        f = self.spec.frame
        lines.append(f"帧头={to_hex(f.header) or '(无)'}  帧尾={to_hex(f.tail) or '(无)'}  "
                     f"命令字@{f.command.offset}/{f.command.size}B  校验={f.checksum.type}")
        if not self.spec.commands:
            lines.append("命令表为空（需要补充 commands）")
        for cmd in sorted(self.spec.commands, key=lambda c: c.code):
            req = ", ".join(f"{fd.name}:{fd.type}" for fd in cmd.request) or "-"
            res = ", ".join(f"{fd.name}:{fd.type}" for fd in cmd.response) or "-"
            override = " [已配置回复]" if cmd.code in self.commands else ""
            lines.append(f"  {cmd.code:#04x}  {cmd.name or '-'}{override}\n"
                         f"        请求 {req}\n        响应 {res}")
        return "\n".join(lines)

    def reply_preview(self, cmd: CommandDef) -> bytes:
        """用默认配置为某个命令生成一条示例响应帧，便于自检。"""
        ctx: dict[str, Any] = {fd.name: 0 for fd in cmd.request}
        cfg = self.commands.get(cmd.code, ReplyConfig())
        data = self._build_data(cmd, cfg, ctx)
        return encode_frame(self.spec, cmd.code, data)
