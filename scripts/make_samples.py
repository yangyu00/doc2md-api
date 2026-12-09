"""生成端到端自测用的样例文件。

产出：带文字的 PNG、含标题/列表/表格/插图的 docx、文本型 PDF、扫描型 PDF。
运行：python scripts/make_samples.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_DIR = PROJECT_ROOT / "samples"
FONT_PATH = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"


def _font(size: int):
    try:
        return ImageFont.truetype(FONT_PATH, size, index=0)
    except Exception:  # noqa: BLE001
        return ImageFont.load_default()


def _fitz():
    """延迟导入 PyMuPDF：优先新包名，老版本回退到 fitz shim。"""
    try:
        import pymupdf

        return pymupdf
    except ImportError:  # pragma: no cover
        import fitz

        return fitz


def make_image(path: Path) -> None:
    width, height = 900, 640
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)

    draw.text((60, 40), "图像解析测试样张", font=_font(40), fill="black")
    draw.text((60, 120), "一、基本信息", font=_font(28), fill="black")

    lines = [
        "编号：IMG-2026-1208",
        "日期：2026-12-08",
        "金额：人民币 12800 元",
        "结论：样张用于验证图片转 Markdown 的完整链路。",
    ]
    y = 175
    for line in lines:
        draw.text((80, y), line, font=_font(24), fill="black")
        y += 46

    draw.rectangle([60, 400, 840, 590], outline="black", width=3)
    draw.text((85, 420), "项目 | 数量 | 单价", font=_font(24), fill="black")
    draw.text((85, 465), "A 型 | 10 | 800", font=_font(24), fill="black")
    draw.text((85, 510), "B 型 | 6 | 800", font=_font(24), fill="black")
    draw.text((85, 555), "合计 | 16 | 12800", font=_font(24), fill="black")

    image.save(path)


def make_long_image(path: Path) -> None:
    """超长图，用来验证自动切片。"""
    width, height = 800, 3200
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.text((50, 40), "长图切片测试", font=_font(38), fill="black")
    for index in range(1, 41):
        draw.text(
            (60, 120 + index * 72),
            f"第 {index:02d} 行：这是长图中的一段测试文字，用于验证切片是否完整。",
            font=_font(22),
            fill="black",
        )
    image.save(path)


def make_docx(path: Path, image_path: Path) -> None:
    from docx import Document
    from docx.shared import Inches

    document = Document()
    document.add_heading("文档解析测试报告", level=1)
    document.add_paragraph("本文档用于验证 docx 转 Markdown 的解析效果。")

    document.add_heading("一、概述", level=2)
    document.add_paragraph("文档包含普通段落、加粗文字、列表、表格与插图。")
    paragraph = document.add_paragraph("重点说明：")
    bold_run = paragraph.add_run("加粗强调内容")
    bold_run.bold = True
    paragraph.add_run("，以及紧随其后的普通文字。")

    document.add_heading("二、要点列表", level=2)
    document.add_paragraph("列表项一：校验标题层级", style="List Bullet")
    document.add_paragraph("列表项二：校验列表符号", style="List Bullet")

    document.add_heading("三、数据表格", level=2)
    table = document.add_table(rows=3, cols=3)
    rows = [
        ["项目", "数量", "金额"],
        ["A 型", "10", "8000"],
        ["B 型", "6", "4800"],
    ]
    for row_index, row in enumerate(rows):
        for column_index, value in enumerate(row):
            table.cell(row_index, column_index).text = value

    document.add_heading("四、插图", level=2)
    document.add_paragraph("下方为文档内嵌图片：")
    document.add_picture(str(image_path), width=Inches(3.2))

    document.save(str(path))


def make_text_pdf(path: Path) -> None:
    fitz = _fitz()

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 90), "PDF 解析测试报告", fontsize=22, fontname="china-s")
    page.insert_text((72, 130), "一、文本层测试", fontsize=15, fontname="china-s")

    body = [
        "本页为文本型 PDF，验证本地文本抽取与标题层级还原。",
        "编号：PDF-2026-1208",
        "日期：2026-12-08",
        "金额：人民币 25600 元",
    ]
    y = 170
    for line in body:
        page.insert_text((72, y), line, fontsize=12, fontname="china-s")
        y += 26

    page.insert_text((72, 320), "二、结论", fontsize=15, fontname="china-s")
    page.insert_text((72, 360), "文本型页面无需调用视觉模型即可还原。", fontsize=12, fontname="china-s")

    document.save(str(path))
    document.close()


def make_text_pdf_with_image(path: Path, image_path: Path) -> None:
    """文本型 PDF + 一张内嵌位图，用于验证内嵌图片的说明生成。"""
    fitz = _fitz()

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 80), "PDF 内嵌图片测试报告", fontsize=22, fontname="china-s")
    page.insert_text((72, 120), "一、页面说明", fontsize=15, fontname="china-s")

    body = [
        "本页为文本型页面，用于验证本地文本抽取与插图说明同时生效。",
        "编号：PDF-IMG-2026-1208",
        "日期：2026-12-08",
        "说明：本页下方插入了一张位图，应被抽取并调用视觉模型生成一句说明。",
    ]
    y = 160
    for line in body:
        page.insert_text((72, y), line, fontsize=12, fontname="china-s")
        y += 26

    page.insert_text((72, 300), "二、插图", fontsize=15, fontname="china-s")
    page.insert_image(fitz.Rect(72, 330, 500, 620), filename=str(image_path))

    document.save(str(path))
    document.close()


def make_scanned_pdf(path: Path, image_path: Path) -> None:
    fitz = _fitz()

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_image(fitz.Rect(20, 60, 575, 460), filename=str(image_path))
    document.save(str(path))
    document.close()


def make_legacy_doc(target: Path, docx_path: Path) -> bool:
    """用 LibreOffice 把 docx 另存为老式 .doc，用于验证 legacy-doc 解析器。"""
    binary = shutil.which("soffice") or shutil.which("libreoffice")
    if not binary:
        print("  （跳过 .doc 样例：未检测到 LibreOffice）")
        return False

    try:
        # LibreOffice 需要一个可写的用户配置目录，指向临时目录以免污染样例目录
        with tempfile.TemporaryDirectory(prefix="doc2md-sample-") as tmp_home:
            env = dict(os.environ)
            env["HOME"] = tmp_home
            subprocess.run(
                [
                    binary, "--headless", "--norestore", "--nologo",
                    "--convert-to", "doc", "--outdir", str(target.parent), str(docx_path),
                ],
                capture_output=True,
                timeout=180,
                env=env,
                check=False,
            )
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"  （跳过 .doc 样例：LibreOffice 转换失败 {exc}）")
        return False
    return target.exists()


def main() -> int:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    image_path = SAMPLES_DIR / "sample_image.png"
    docx_path = SAMPLES_DIR / "sample_document.docx"

    make_image(image_path)
    make_long_image(SAMPLES_DIR / "sample_long_image.png")
    make_docx(docx_path, image_path)
    make_legacy_doc(SAMPLES_DIR / "sample_document.doc", docx_path)
    make_text_pdf(SAMPLES_DIR / "sample_text.pdf")
    make_text_pdf_with_image(SAMPLES_DIR / "sample_text_with_image.pdf", image_path)
    make_scanned_pdf(SAMPLES_DIR / "sample_scanned.pdf", image_path)

    print(f"样例已生成到 {SAMPLES_DIR}")
    for item in sorted(SAMPLES_DIR.iterdir()):
        print(f"  - {item.name}  {item.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
