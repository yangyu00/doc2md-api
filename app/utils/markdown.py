"""Markdown 表格渲染与单元格清洗（docx / pdf / 纯文本共用）。

之前 docx 与 text 各写了一份「补齐列宽 + 表头分隔行」的逻辑，pdf 还得反向
从 docx 里借函数。统一到这里，三处只保留各自的「怎么取出二维数据」。
"""

from __future__ import annotations


def clean_cell(text: str) -> str:
    """压平换行、转义竖线，避免破坏表格结构。"""
    return " ".join((text or "").split()).replace("|", "\\|")


def rows_to_markdown(rows: list[list[str]]) -> str:
    """把二维单元格数据渲染成标准 Markdown 表格；全空或空输入返回空串。"""
    if not rows:
        return ""
    width = max((len(row) for row in rows), default=0)
    if width == 0:
        return ""
    padded = [list(row) + [""] * (width - len(row)) for row in rows]
    if not any(any(cell.strip() for cell in row) for row in padded):
        return ""

    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in padded[1:])
    return "\n".join(lines)
