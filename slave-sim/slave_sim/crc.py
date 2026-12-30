"""校验算法与十六进制工具。"""
from __future__ import annotations

import re

_HEX_RE = re.compile(r"[^0-9a-fA-F]")


def parse_hex(text: str) -> bytes:
    """把 "AA 55" / "0xAA0x55" / "aa55" 转成 bytes。"""
    if not text:
        return b""
    t = text.strip().replace("0x", "").replace("0X", "")
    t = _HEX_RE.sub("", t)
    if len(t) % 2:
        raise ValueError(f"十六进制长度必须为偶数: {text!r}")
    return bytes.fromhex(t)


def to_hex(data: bytes, sep: str = " ") -> str:
    return sep.join(f"{b:02X}" for b in data)


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def crc8(data: bytes, poly: int = 0x07, init: int = 0x00) -> int:
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ poly) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def sum8(data: bytes) -> int:
    return sum(data) & 0xFF


def xor8(data: bytes) -> int:
    x = 0
    for b in data:
        x ^= b
    return x


def sum16(data: bytes) -> int:
    return sum(data) & 0xFFFF


ALGORITHMS = {
    "none": None,
    "sum8": sum8,
    "sum16": sum16,
    "xor8": xor8,
    "crc8": crc8,
    "crc16_modbus": crc16_modbus,
    "crc16_ccitt_false": crc16_ccitt_false,
}

# 各算法默认字节序：Modbus 的 CRC 低字节在前
DEFAULT_CHECKSUM_ENDIAN = {"crc16_modbus": "little"}


def checksum_size(name: str) -> int:
    if name in ("none", None, ""):
        return 0
    if name in ("crc16_modbus", "crc16_ccitt_false", "sum16"):
        return 2
    if name in ("sum8", "xor8", "crc8"):
        return 1
    raise ValueError(f"不支持的校验算法: {name}，可选: {sorted(ALGORITHMS)}")


def compute_checksum(name: str, data: bytes) -> bytes:
    size = checksum_size(name)
    if size == 0:
        return b""
    fn = ALGORITHMS[name]
    value = fn(data)
    order = DEFAULT_CHECKSUM_ENDIAN.get(name, "big")
    return value.to_bytes(size, order)
