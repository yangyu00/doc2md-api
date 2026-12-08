"""老式 .doc / .rtf / .odt → Markdown。

这些格式二进制结构复杂，自己解析容易出错，常见做法是先转成 docx 再走 docx 流程。
这里用系统自带的 LibreOffice（soffice --headless）做转换。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import uuid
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

        # 输入文件可能落在 Windows/macOS Docker 挂载卷上，LibreOffice 在这类文件系统上
        # 直接打开容易触发文件锁/IO 问题；先复制到容器原生临时目录再转换。
        with tempfile.TemporaryDirectory(prefix="doc2md-legacy-") as tmp:
            work_dir = Path(tmp)
            staged = work_dir / source.filename
            shutil.copyfile(source.path, staged)
            converted = await self._convert(staged, work_dir)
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
        # LibreOffice 的用户配置目录（UserInstallation）必须放在「容器原生、当前用户可写」
        # 的文件系统上。默认的 ~/.config 在两种场景会初始化失败：
        #   1) 容器以宿主机 uid 非 root 运行、镜像里没有该 uid 的账户记录；
        #   2) HOME 落在 Windows/macOS 的 bind mount 上（文件锁支持不完整）。
        # 二者都会报 "The application cannot be started. User installation could not
        # be completed."。因此显式指到容器内临时目录，并给每次转换一个独立 profile，
        # 避免并发转换共用同一 profile 时的锁冲突。
        profile_dir = out_dir / f"lo-profile-{uuid.uuid4().hex}"
        profile_url = profile_dir.resolve().as_uri()

        command = [
            str(self._binary),
            "--headless",
            "--norestore",
            "--nologo",
            "--nofirststartwizard",
            "--nodefault",
            "--nolockcheck",
            f"-env:UserInstallation={profile_url}",
            "--convert-to",
            "docx",
            "--outdir",
            str(out_dir),
            str(path),
        ]
        # 补齐 LibreOffice 运行所需的最小环境：
        # HOME/TMPDIR 指向容器内可写目录，避免去写宿主机挂载卷或无账户的家目录；
        # USER/LOGNAME 给非 root、无 passwd 条目的 uid 一个占位，部分版本初始化 profile 会读取；
        # LANG/LC_ALL 给个 UTF-8 默认，缺失 locale 时个别版本也会启动异常。
        env = {
            "HOME": str(out_dir),
            "TMPDIR": str(out_dir),
            "USER": "doc2md",
            "LOGNAME": "doc2md",
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        }

        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=180)
        except asyncio.TimeoutError as exc:
            process.kill()
            raise ParseFailed("LibreOffice 转换超时（>180s）") from exc

        if process.returncode != 0:
            message = stderr.decode("utf-8", errors="ignore").strip()[:300]
            raise ParseFailed(f"LibreOffice 转换失败：{message or process.returncode}")

        produced = sorted(out_dir.glob("*.docx"))
        if not produced:
            raise ParseFailed("LibreOffice 未产出 docx 文件")
        return produced[0]
