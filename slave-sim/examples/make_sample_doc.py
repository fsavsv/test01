"""生成一份「像真实交付物」的协议文档，用来验证 parse 链路。

运行: python examples/make_sample_doc.py
产出: examples/温控下位机协议.docx 与 .md
"""
from __future__ import annotations

from pathlib import Path

from docx import Document

HERE = Path(__file__).resolve().parent

FRAME_ROWS = [
    ("1", "帧头", "2", "固定为 0xAA 0x55"),
    ("2", "设备地址", "1", "1~247，0 表示广播"),
    ("3", "长度", "2", "大端，长度域之后的字节数（含命令字、数据域、CRC）"),
    ("4", "命令字", "1", "见命令表"),
    ("5", "数据域", "N", "变长，按命令定义"),
    ("6", "CRC16", "2", "CRC16/MODBUS 校验，覆盖帧头到数据域，低字节在前"),
]

COMMAND_ROWS = [
    ("0x03", "读保持寄存器", "读连续寄存器", "起始地址(2B) + 数量(2B)", "起始地址 + 数量 + 数据(数量*2 B)"),
    ("0x06", "写单个寄存器", "写一个寄存器", "寄存器地址(2B) + 值(2B)", "原样回显 4B"),
    ("0x10", "写多个寄存器", "批量写寄存器", "起始地址 + 数量 + 数据", "起始地址 + 数量"),
    ("0x01", "心跳", "状态查询", "无", "状态(1B) + 时间戳(4B)"),
]

PARAGRAPHS = [
    ("温控下位机通信协议 V1.2", "Title"),
    ("1. 通信方式", "Heading 1"),
    ("上位机与下位机通过以太网 TCP 长连接通信，默认端口 5020；亦可通过 RS485 串口通信，"
     "波特率 9600，8N1。所有多字节整数字段均采用大端（Big-Endian）字节序。", None),
    ("2. 帧格式", "Heading 1"),
    ("每帧由帧头、设备地址、长度、命令字、数据域和 CRC16 校验组成，具体如下表。", None),
    ("3. 命令表", "Heading 1"),
    ("命令字定义如下，未定义命令字下位机应返回错误应答。", None),
    ("4. 应答要求", "Heading 1"),
    ("下位机收到请求后应在 200ms 内应答；校验错误的帧应丢弃并计数。", None),
]


def build_docx(path: Path) -> None:
    doc = Document()
    for text, style in PARAGRAPHS:
        if text == "2. 帧格式":
            doc.add_heading(text, level=1)
            table = doc.add_table(rows=1, cols=4)
            table.style = "Table Grid"
            for cell, value in zip(table.rows[0].cells, ("序号", "字段", "长度(字节)", "说明")):
                cell.text = value
            for row in FRAME_ROWS:
                cells = table.add_row().cells
                for cell, value in zip(cells, row):
                    cell.text = value
        elif text == "3. 命令表":
            doc.add_heading(text, level=1)
            table = doc.add_table(rows=1, cols=5)
            table.style = "Table Grid"
            for cell, value in zip(table.rows[0].cells, ("命令字", "功能", "说明", "请求数据", "响应数据")):
                cell.text = value
            for row in COMMAND_ROWS:
                cells = table.add_row().cells
                for cell, value in zip(cells, row):
                    cell.text = value
        elif style:
            doc.add_heading(text, level=1) if style.startswith("Heading") else doc.add_paragraph(text)
        else:
            doc.add_paragraph(text)
    doc.save(str(path))


def build_markdown(path: Path) -> None:
    lines = ["# 温控下位机通信协议 V1.2", "", "## 1. 通信方式", "",
             "上位机与下位机通过以太网 TCP 长连接通信，默认端口 5020；亦可通过 RS485 串口通信，"
             "波特率 9600，8N1。所有多字节整数字段均采用大端（Big-Endian）字节序。", "",
             "## 2. 帧格式", "", "| 序号 | 字段 | 长度(字节) | 说明 |", "| --- | --- | --- | --- |"]
    lines += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in FRAME_ROWS]
    lines += ["", "## 3. 命令表", "", "| 命令字 | 功能 | 说明 | 请求数据 | 响应数据 |",
              "| --- | --- | --- | --- | --- |"]
    lines += [f"| {a} | {b} | {c} | {d} | {e} |" for a, b, c, d, e in COMMAND_ROWS]
    lines += ["", "## 4. 应答要求", "", "下位机收到请求后应在 200ms 内应答；校验错误的帧应丢弃并计数。", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    docx_path = HERE / "温控下位机协议.docx"
    md_path = HERE / "温控下位机协议.md"
    build_docx(docx_path)
    build_markdown(md_path)
    print(f"已生成 {docx_path.name} 与 {md_path.name}")
