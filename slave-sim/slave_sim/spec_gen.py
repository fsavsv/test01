"""从文档抽取「协议草稿」。

两档能力：
  1. 文档里有规范的帧格式表 / 命令表时，按表结构推导字段偏移，置信度高；
  2. 只有自然语言描述时，用关键词 + 十六进制片段做启发式猜测，并把推测点写进注释，
     由人工确认。宁可标注清楚，也不假装全自动。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .crc import parse_hex, to_hex
from .doc_extract import Document
from .spec import dump_yaml

HEX_SEQ = re.compile(
    r"(?:0[xX])?([0-9A-Fa-f]{2})(?:[\s,，、\-]+(?:0[xX])?([0-9A-Fa-f]{2})){1,5}")
# 单字节帧头（如 0x7E）必须带 0x 前缀，避免把普通数字误当成帧头
SINGLE_HEX = re.compile(r"0[xX]([0-9A-Fa-f]{2})\b")

NAME_WORDS = ("字段", "域", "名称", "项目", "含义")
SIZE_WORDS = ("长度", "字节数", "字节", "大小", "size", "len")
CODE_WORDS = ("命令字", "命令码", "功能码", "指令码", "功能号", "cmd", "code", "命令")
DESC_WORDS = ("说明", "含义", "功能", "名称", "描述", "用途", "备注")
REQ_WORDS = ("请求", "上行", "读命令", "发送")
RES_WORDS = ("响应", "应答", "下行", "返回")


@dataclass
class Detection:
    spec: dict[str, Any]
    notes: list[str] = field(default_factory=list)
    confidence: str = "low"


# ---------------------------------------------------------------- 基础猜测


def hex_near(text: str, keywords: tuple[str, ...], window: int = 80) -> bytes:
    for kw in keywords:
        for m in re.finditer(kw, text, re.IGNORECASE):
            fragment = text[m.end():m.end() + window]
            hit = HEX_SEQ.search(fragment)
            if hit:
                return parse_hex(hit.group(0))
            single = SINGLE_HEX.search(fragment)
            if single:
                return bytes([int(single.group(1), 16)])
    return b""


def guess_checksum(text: str) -> tuple[str, str]:
    low = text.lower()
    if "crc16" in low or "crc-16" in low or "crc 16" in low:
        kind = "crc16_modbus" if ("modbus" in low or "0a001" in low or "a001" in low) else "crc16_ccitt_false"
        covers = "cmd_to_end" if "命令字之后" in text else "header_to_end"
        return kind, covers
    if "crc8" in low or "crc-8" in low:
        return "crc8", "header_to_end"
    if "异或" in text:
        return "xor8", "header_to_end"
    if "累加和" in text or "校验和" in text or "sum" in low:
        size_hint = re.search(r"(累加和|校验和)[^0-9]{0,12}(\d)\s*字节", text)
        if size_hint and size_hint.group(2) == "2":
            return "sum16", "header_to_end"
        return "sum8", "header_to_end"
    if "校验" in text or "checksum" in low:
        return "crc16_modbus", "header_to_end"
    return "none", "header_to_end"


def guess_endian(text: str) -> str:
    if "小端" in text or "little endian" in text.lower():
        return "little"
    return "big"


def guess_transport(text: str) -> dict[str, Any]:
    low = text.lower()
    net = any(k in text for k in ("以太网", "网口", "TCP", "UDP")) or "tcp" in low
    serial_kw = any(k in text for k in ("RS485", "RS232", "RS-485", "RS-232", "串口", "UART")) or "modbus rtu" in low
    baud = re.search(r"波特率[^\d]{0,6}(\d{3,6})", text)
    if serial_kw and not net:
        cfg: dict[str, Any] = {"type": "serial", "device": "/dev/ttyUSB0",
                               "baud": int(baud.group(1)) if baud else 9600}
        fmt = re.search(r"\b([78])\s*([NEO])\s*([12])\b", text)
        if fmt:
            cfg.update(bytesize=int(fmt.group(1)), parity=fmt.group(2), stopbits=int(fmt.group(3)))
        return cfg
    port = re.search(r"(?:端口|port)[^\d]{0,6}(\d{2,5})", text, re.IGNORECASE)
    return {"type": "tcp", "host": "0.0.0.0", "port": int(port.group(1)) if port else 5020}


def _size_of(cell: str) -> int | None:
    m = re.search(r"(\d+)", cell)
    if not m:
        return None
    return int(m.group(1))


def _norm(cell: str) -> str:
    return cell.replace(" ", "").replace("\u3000", "").lower()


def _hit(cell: str, words: tuple[str, ...]) -> bool:
    low = _norm(cell)
    return any(w.lower() in low for w in words)


# ---------------------------------------------------------------- 帧格式表


def find_layout_table(doc: Document) -> tuple[list[list[str]], dict[int, int]] | None:
    """找「帧格式」表：表头同时含名称列与长度列。"""
    for block in doc.tables:
        for idx, row in enumerate(block.rows[:3]):
            name_col = next((i for i, c in enumerate(row) if _hit(c, NAME_WORDS)), None)
            size_col = next((i for i, c in enumerate(row) if _hit(c, SIZE_WORDS) and i != name_col), None)
            if name_col is None or size_col is None:
                continue
            rows = block.rows[idx + 1:]
            if len(rows) >= 2:
                return rows, {"name": name_col, "size": size_col}
    return None


def layout_from_table(rows: list[list[str]], cols: dict[int, int], text: str,
                      notes: list[str]) -> dict[str, Any]:
    frame: dict[str, Any] = {}
    offset = 0

    for row in rows:
        name = row[cols["name"]] if cols["name"] < len(row) else ""
        if not name:
            continue
        size = _size_of(row[cols["size"]]) if cols["size"] < len(row) else None
        desc = " ".join(row)
        key = _norm(name)

        if any(k in key for k in ("帧头", "起始", "同步", "包头", "引导", "header")):
            header = hex_near(desc, ("0x", "帧头", "起始")) or \
                hex_near(text, ("帧头", "起始符", "同步头", "包头"))
            if header:
                frame["header"] = to_hex(header)
            else:
                notes.append(f"帧字段「{name}」未找到十六进制取值，请补 frame.header")
            offset += size or 0
        elif any(k in key for k in ("校验", "crc", "check", "bcc")):
            kind, covers = guess_checksum(name + desc)
            frame["checksum"] = {"type": kind, "covers": covers}
        elif any(k in key for k in ("命令", "功能码", "指令", "cmd", "code")):
            frame["command"] = {"offset": offset, "size": size or 1, "endian": "big"}
            offset += size or 0
        elif any(k in key for k in ("地址", "站点", "设备号", "addr", "slave")):
            frame["address"] = {"offset": offset, "size": size or 1, "endian": "big"}
            offset += size or 0
        elif any(k in key for k in ("长度", "len")):
            includes = "after_length"
            if "总长" in desc or "整帧" in desc:
                includes = "full_frame"
            elif "数据长度" in desc or "数据域长度" in desc:
                includes = "data"
            frame["length"] = {
                "offset": offset, "size": size or 2,
                "endian": guess_endian(desc), "includes": includes,
                "relative_to": "after_header" if "帧头之后" in desc else "frame_start",
            }
            offset += size or 0
        elif any(k in key for k in ("数据", "负载", "内容", "data", "payload")):
            notes.append(f"数据域「{name}」长度不定，需按命令表拆分请求/响应字段")
        else:
            notes.append(f"未识别的帧字段「{name}」(长度 {size})，已跳过，请人工确认偏移")
            offset += size or 0

    frame.setdefault("checksum", {"type": "none", "covers": "header_to_end"})
    if "command" not in frame:
        frame["command"] = {"offset": offset or 1, "size": 1, "endian": "big"}
        notes.append("未识别到命令字位置，暂按 offset=1/size=1 处理")
    frame.setdefault("max_frame", 512)
    return frame



# ---------------------------------------------------------------- 命令表


def find_command_table(doc: Document) -> tuple[list[list[str]], dict[str, int]] | None:
    for block in doc.tables:
        for idx, row in enumerate(block.rows[:3]):
            code_col = next((i for i, c in enumerate(row) if _hit(c, CODE_WORDS)), None)
            if code_col is None:
                continue
            desc_col = next((i for i, c in enumerate(row) if _hit(c, DESC_WORDS) and i != code_col), None)
            rows = block.rows[idx + 1:]
            if not rows:
                continue
            cols = {"code": code_col, "desc": desc_col if desc_col is not None else -1}
            for key, words in (("request", REQ_WORDS), ("response", RES_WORDS)):
                col = next((i for i, c in enumerate(row) if _hit(c, words)), None)
                if col is not None:
                    cols[key] = col
            return rows, cols
    return None


def _parse_codes(cell: str) -> list[int]:
    codes: list[int] = []
    for token in re.split(r"[/,，、;\s]+", cell.strip()):
        text = token.strip().rstrip("Hh")
        text = text.replace("h", "")
        if not text:
            continue
        try:
            codes.append(int(text, 16) if not text.lower().startswith("0x") else int(text, 16))
        except ValueError:
            continue
    return codes


def commands_from_table(rows: list[list[str]], cols: dict[str, int],
                       notes: list[str]) -> list[dict[str, Any]]:
    commands: list[dict[str, Any]] = []
    for row in rows:
        code_cell = row[cols["code"]] if cols["code"] < len(row) else ""
        codes = _parse_codes(code_cell)
        if not codes:
            continue
        name = row[cols["desc"]] if 0 <= cols.get("desc", -1) < len(row) else ""
        desc_parts = []
        for key, label in (("request", "请求"), ("response", "响应")):
            col = cols.get(key)
            if col is not None and col < len(row) and row[col].strip():
                desc_parts.append(f"{label}: {row[col].strip()}")
        for code in codes:
            if any(c["code"] == f"0x{code:02X}" for c in commands):
                continue
            commands.append({
                "code": f"0x{code:02X}",
                "name": name or f"命令 {code:#04x}",
                "desc": "; ".join(desc_parts),
                "request": {"fields": []},
                "response": {"fields": []},
            })
    if commands:
        notes.append(f"从命令表识别到 {len(commands)} 条命令，请求/响应字段需按协议正文补充")
    return commands


# ---------------------------------------------------------------- 汇总


def _fallback_frame(text: str, notes: list[str]) -> dict[str, Any]:
    header = hex_near(text, ("帧头", "起始符", "同步头", "包头", "引导码", "header"))
    kind, covers = guess_checksum(text)
    frame: dict[str, Any] = {
        "header": to_hex(header),
        "checksum": {"type": kind, "covers": covers},
        "command": {"offset": len(header) + 3 if header else 1, "size": 1, "endian": "big"},
        "max_frame": 512,
    }
    if header:
        frame["length"] = {"offset": len(header) + 1, "size": 2, "endian": "big",
                           "includes": "after_length", "relative_to": "frame_start"}
        notes.append("未找到帧格式表：长度域偏移按「帧头+地址(1B)」推测，请对照文档确认")
    else:
        frame["delimiter"] = "0D 0A"
        notes.append("未识别到帧头，暂按行结束符 0D 0A 切帧，请确认是否为文本协议")
    if kind == "none":
        notes.append("未识别到校验方式，暂按无校验处理")
    return frame


def analyse(doc: Document) -> Detection:
    text = doc.text
    notes: list[str] = []
    confidence = "low"

    layout = find_layout_table(doc)
    if layout:
        rows, cols = layout
        frame = layout_from_table(rows, cols, text, notes)
        confidence = "medium"
        notes.insert(0, "已按文档中的帧格式表推导字段偏移")
    else:
        frame = _fallback_frame(text, notes)

    checksum_kind = frame.get("checksum", {}).get("type", "none")
    if checksum_kind != "none":
        notes.append(f"校验方式推测为 {checksum_kind}")
    if "header" not in frame or not frame["header"]:
        notes.append("未识别出帧头字节，请填写 frame.header")

    command_table = find_command_table(doc)
    commands: list[dict[str, Any]] = []
    if command_table:
        rows, cols = command_table
        commands = commands_from_table(rows, cols, notes)
        if commands:
            confidence = "high" if layout else "medium"
    if not commands:
        notes.append("未识别到命令表，commands 为空，需要手工补全或提供更结构化的命令表")

    spec = {
        "name": Path(doc.path).stem,
        "transport": guess_transport(text),
        "frame": frame,
        "unknown_command": {"action": "ignore"},
        "commands": commands,
    }
    return Detection(spec=spec, notes=notes, confidence=confidence)


def build_draft(doc: Document) -> str:
    detection = analyse(doc)
    header = [
        f"# 由 slave-sim 从《{Path(doc.path).name}》自动生成，置信度: {detection.confidence}",
        "# 请务必对照协议原文核对：字节偏移、字节序、校验范围、字段类型。",
        "# 修改后可用 `python -m slave_sim validate protocol.yaml` 自检。",
    ]
    if detection.notes:
        header.append("#")
        header.append("# 识别说明 / 待确认项：")
        for note in detection.notes:
            header.append(f"#   - {note}")
    return dump_yaml(detection.spec, "\n".join(header))


def build_replies_draft(spec: dict[str, Any], doc: Document) -> str:
    lines = [
        f"# {spec.get('name', 'simulator')} 的应答配置（热加载，改完保存即生效）",
        "# values 里可用：$echo(字段名) / $counter / $now / $random(0,100) / $len(字段名)",
        "# 也可用 raw: \"01 02 00 0A\" 直接给出整个数据域；delay_ms 控制应答延迟。",
        "",
        "default:",
        "  delay_ms: 0",
        "  values: {}",
        "",
        "commands:",
    ]
    for cmd in spec.get("commands", []):
        lines.append(f'  "{cmd["code"]}":')
        if cmd.get("name"):
            lines.append(f"    # {cmd['name']}")
        lines.append("    values: {}")
    if not spec.get("commands"):
        lines.append("  { }")
    return "\n".join(lines) + "\n"
