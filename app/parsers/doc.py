"""老式 .doc / .rtf / .odt → Markdown。

这些格式二进制结构复杂，自己解析容易出错，常见做法是先转成 docx 再走 docx 流程。
这里用系统自带的 LibreOffice（soffice --headless）做转换。
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from app.core.filetypes import mime_for_extension
from app.core.exceptions import DependencyMissing, ParseFailed
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.parsers.docx import DocxParser


class LegacyDocParser(BaseParser):
    name = "legacy-doc"
    extensions = {".doc", ".rtf", ".odt", ".wps"}
    description = "老式 Word 格式：经 LibreOffice 转 docx 后复用 docx 解析"

    def __init__(self) -> None:
        self._docx_parser = DocxParser()
        self._binary = shutil.which("soffice") or shutil.which("libreoffice")

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        if not self._binary:
            raise DependencyMissing(
                "当前环境未检测到 LibreOffice，无法解析 "
                f"{source.extension} 文件；请安装 libreoffice 后重试"
            )

        with tempfile.TemporaryDirectory(prefix="doc2md-legacy-") as tmp:
            work_dir = Path(tmp)
            converted = await self._convert(source.path, work_dir)
            converted_source = SourceFile(
                path=converted,
                filename=f"{Path(source.filename).stem}.docx",
                extension=".docx",
                mime=mime_for_extension(".docx"),
                size=converted.stat().st_size,
            )
            result = await self._docx_parser.parse(ctx, converted_source)

        result.parser = self.name
        result.meta["converted_via"] = "libreoffice"
        result.meta["source_format"] = source.extension
        result.warnings.insert(
            0,
            f"{source.extension} 为老式格式，已通过 LibreOffice 转换后解析，"
            "复杂版式（分栏、文本框、艺术字）可能有轻微差异",
        )
        return result

    async def _convert(self, path: Path, out_dir: Path) -> Path:
        command = [
            str(self._binary),
            "--headless",
            "--norestore",
            "--nologo",
            "--convert-to",
            "docx",
            "--outdir",
            str(out_dir),
            str(path),
        ]
        # LibreOffice 首次运行需要可写的用户配置目录，把它指到临时目录里
        env = {"HOME": str(out_dir), "PATH": "/usr/bin:/bin:/usr/local/bin"}

        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=120)
        except asyncio.TimeoutError as exc:
            process.kill()
            raise ParseFailed("LibreOffice 转换超时（>120s）") from exc

        if process.returncode != 0:
            message = stderr.decode("utf-8", errors="ignore").strip()[:300]
            raise ParseFailed(f"LibreOffice 转换失败：{message or process.returncode}")

        produced = sorted(out_dir.glob("*.docx"))
        if not produced:
            raise ParseFailed("LibreOffice 未产出 docx 文件")
        return produced[0]
