"""解析保真度测试：HTML 结构化转换 + docx 合并单元格去重留白。

双栏 PDF 排序不在本轮范围内（按约定不做）。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.parsers.text as text_module
from app.parsers.docx import table_to_markdown
from app.parsers.text import html_to_markdown
from tests.support import make_app as _make_app

HTML_SAMPLE = """<!doctype html>
<html><head><title>忽略</title><style>.hidden{}</style></head><body>
<script>alert('should be stripped')</script>
<h1>一级标题</h1>
<h2>二级标题</h2>
<p>正文含 <b>粗体</b>、<i>斜体</i> 与 <a href="https://example.com/docs">文档链接</a>。</p>
<img src="assets/pic.png" alt="架构示意图">
<ul><li>甲</li><li>乙<ul><li>子项</li></ul></li></ul>
<blockquote>引用段落</blockquote>
<pre><code class="language-python">print("hi")</code></pre>
<table><thead><tr><th>列 A</th><th>列 B</th></tr></thead>
<tbody><tr><td>1</td><td>2</td></tr></tbody></table>
</body></html>"""


def _merged_table_docx() -> bytes:
    """造一个同时含横向合并（gridSpan）与纵向合并（vMerge）的真实 docx。"""
    from docx import Document

    document = Document()
    table = document.add_table(rows=3, cols=3)

    # 第一行三列横向合并
    table.cell(0, 0).merge(table.cell(0, 2))
    # 第一列第 2、3 行纵向合并
    table.cell(1, 0).merge(table.cell(2, 0))

    table.cell(0, 0).text = "跨三列表头"
    table.cell(1, 0).text = "纵向跨度"
    for row, col in ((1, 1), (1, 2), (2, 1), (2, 2)):
        table.cell(row, col).text = f"r{row}c{col}"

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------ HTML


def test_html_keeps_links_images_tables_and_code() -> None:
    pytest.importorskip("markdownify")
    markdown = html_to_markdown(HTML_SAMPLE)

    assert "# 一级标题" in markdown
    assert "## 二级标题" in markdown
    assert "**粗体**" in markdown
    assert "[文档链接](https://example.com/docs)" in markdown
    assert "![架构示意图](assets/pic.png)" in markdown
    assert "| 列 A | 列 B |" in markdown
    assert "```python" in markdown
    assert "> 引用段落" in markdown
    assert "- 子项" in markdown  # 嵌套列表层级保留
    assert "alert(" not in markdown  # script 被剥离
    assert "hidden" not in markdown  # style 被剥离


def test_html_regex_fallback_still_works(monkeypatch) -> None:
    """老环境没装 markdownify 时降级路径不能崩，且仍能剥掉脚本。"""
    monkeypatch.setattr(text_module, "_MARKDOWNIFY_AVAILABLE", False)
    markdown = html_to_markdown("<script>x()</script><h2>标题</h2><p>正文</p>")

    assert "## 标题" in markdown
    assert "正文" in markdown
    assert "x()" not in markdown


def test_html_upload_end_to_end(tmp_path: Path) -> None:
    pytest.importorskip("markdownify")
    app, _ = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert",
            files={"file": ("page.html", HTML_SAMPLE.encode("utf-8"))},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["parser"] == "text"
    assert body["extension"] == ".html"
    assert "[文档链接](https://example.com/docs)" in body["markdown"]
    assert "![架构示意图](assets/pic.png)" in body["markdown"]


def test_plain_text_formats_unchanged() -> None:
    """非 HTML 的纯文本格式不应受改造影响。"""
    from app.parsers.text import delimited_to_markdown

    markdown = delimited_to_markdown("a,b\nc,d", ",")
    assert markdown.splitlines() == ["| a | b |", "| --- | --- |", "| c | d |"]


# ------------------------------------------------------------------ docx 合并单元格


def test_merged_cells_are_not_duplicated() -> None:
    from docx import Document

    document = Document(io.BytesIO(_merged_table_docx()))
    table = document.tables[0]

    # 先确认样例真的产生了合并：旧路径会把同一内容重复映射多次
    old_rows = [[cell.text for cell in row.cells] for row in table.rows]
    old_hits = sum("跨三列表头" in cell for row in old_rows for cell in row)
    assert old_hits == 3, "测试样例应包含横向合并，否则覆盖不到目标逻辑"

    markdown = table_to_markdown(table)

    assert markdown.count("跨三列表头") == 1
    assert markdown.count("纵向跨度") == 1
    assert "r1c1" in markdown and "r2c2" in markdown

    lines = [line for line in markdown.splitlines() if line.startswith("|")]
    assert len(lines) == 4  # 表头(第 1 行) + 分隔行 + 2 行数据
    assert {line.count("|") for line in lines} == {4}  # 列数对齐


def test_plain_table_output_unchanged() -> None:
    """无合并的普通表格，渲染结果应与旧实现逐字一致。"""
    from docx import Document

    document = Document()
    table = document.add_table(rows=2, cols=2)
    for row in range(2):
        for col in range(2):
            table.cell(row, col).text = f"v{row}{col}"

    assert table_to_markdown(table).splitlines() == [
        "| v00 | v01 |",
        "| --- | --- |",
        "| v10 | v11 |",
    ]


def test_grid_span_only_table() -> None:
    from docx import Document

    document = Document()
    table = document.add_table(rows=2, cols=4)
    table.cell(0, 1).merge(table.cell(0, 2))
    table.cell(0, 1).text = "合并列"
    table.cell(1, 0).text = "a"
    table.cell(1, 1).text = "b"
    table.cell(1, 2).text = "c"
    table.cell(1, 3).text = "d"

    markdown = table_to_markdown(table)
    assert markdown.count("合并列") == 1
    lines = [line for line in markdown.splitlines() if line.startswith("|")]
    assert {line.count("|") for line in lines} == {5}


def test_vmerge_continue_cells_are_blank() -> None:
    from docx import Document

    document = Document()
    table = document.add_table(rows=3, cols=2)
    table.cell(0, 0).merge(table.cell(2, 0))
    table.cell(0, 0).text = "跨三行"
    for row in range(3):
        table.cell(row, 1).text = f"row{row}"

    lines = [line for line in table_to_markdown(table).splitlines() if line.startswith("|")]
    assert lines[0].startswith("| 跨三行 |")
    assert "|  | row1 |" in lines
    assert "|  | row2 |" in lines
    assert sum("跨三行" in line for line in lines) == 1


def test_merged_docx_upload_end_to_end(tmp_path: Path) -> None:
    app, _ = _make_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/convert",
            files={"file": ("merged.docx", _merged_table_docx())},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["parser"] == "docx"
    assert body["markdown"].count("跨三列表头") == 1
    assert body["markdown"].count("纵向跨度") == 1
