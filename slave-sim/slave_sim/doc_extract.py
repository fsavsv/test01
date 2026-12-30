"""把 PDF / Word / 文本协议文档抽取成结构化块（段落 + 表格）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Block:
    kind: str                      # text | table
    page: int = 0
    text: str = ""
    rows: list[list[str]] = field(default_factory=list)

    def as_text(self) -> str:
        if self.kind == "text":
            return self.text
        return "\n".join(" | ".join(cell for cell in row) for row in self.rows)


@dataclass
class Document:
    path: str
    blocks: list[Block]

    @property
    def text(self) -> str:
        return "\n".join(b.as_text() for b in self.blocks)

    @property
    def tables(self) -> list[Block]:
        return [b for b in self.blocks if b.kind == "table"]


def _clean_table(rows) -> list[list[str]]:
    out: list[list[str]] = []
    for row in rows or []:
        cells = [re.sub(r"\s+", " ", str(c or "")).strip() for c in row]
        if any(cells):
            out.append(cells)
    return out


def _from_pdf(path: Path) -> Document:
    blocks: list[Block] = []
    try:
        import pdfplumber
    except ImportError:
        pdfplumber = None
    if pdfplumber is not None:
        with pdfplumber.open(str(path)) as pdf:
            for index, page in enumerate(pdf.pages, start=1):
                text = page.extract_text() or ""
                if text.strip():
                    blocks.append(Block("text", index, text=text))
                for table in page.extract_tables():
                    rows = _clean_table(table)
                    if rows:
                        blocks.append(Block("table", index, rows=rows))
        return Document(str(path), blocks)

    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise SystemExit("解析 PDF 需要 pdfplumber 或 pypdf：pip install pdfplumber") from exc
    reader = PdfReader(str(path))
    for index, page in enumerate(reader.pages, start=1):
        text = page.extract_text() or ""
        if text.strip():
            blocks.append(Block("text", index, text=text))
    return Document(str(path), blocks)


def _from_docx(path: Path) -> Document:
    try:
        from docx import Document as load_docx
        from docx.oxml.ns import qn
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as exc:
        raise SystemExit("解析 Word 需要 python-docx：pip install python-docx") from exc

    doc = load_docx(str(path))
    blocks: list[Block] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            text = "\n".join(t for t in pending if t.strip())
            if text.strip():
                blocks.append(Block("text", 0, text=text))
            pending.clear()

    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            pending.append(Paragraph(child, doc).text)
        elif child.tag == qn("w:tbl"):
            flush()
            rows = _clean_table([[cell.text for cell in row.cells] for row in Table(child, doc).rows])
            if rows:
                blocks.append(Block("table", 0, rows=rows))
    flush()
    return Document(str(path), blocks)


def _from_markdown(path: Path) -> Document:
    text = path.read_text(encoding="utf-8", errors="replace")
    blocks: list[Block] = []
    plain: list[str] = []
    table: list[list[str]] = []

    def flush_table() -> None:
        if len(table) >= 2:
            rows = [r for r in table if not all(re.fullmatch(r":?-{2,}:?", c or "") for c in r)]
            blocks.append(Block("table", 0, rows=[[c.strip() for c in r] for r in rows]))
        table.clear()

    for line in text.splitlines():
        if line.strip().startswith("|") and line.count("|") >= 2:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            table.append(cells)
            continue
        flush_table()
        plain.append(line)
    flush_table()
    header = "\n".join(plain)
    if header.strip():
        blocks.insert(0, Block("text", 0, text=header))
    return Document(str(path), blocks)


def extract(path: str | Path) -> Document:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"文件不存在: {p}")
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        return _from_pdf(p)
    if suffix in (".docx", ".doc"):
        if suffix == ".doc":
            raise SystemExit(".doc 是老格式，请先另存为 .docx 或用 pdftotext/LibreOffice 转换")
        return _from_docx(p)
    if suffix in (".md", ".markdown", ".txt", ".text", ".json", ".yaml", ".yml"):
        return _from_markdown(p)
    raise SystemExit(f"暂不支持的文档类型: {suffix}（支持 pdf / docx / md / txt）")
