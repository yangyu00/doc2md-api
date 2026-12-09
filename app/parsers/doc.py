"""老式 .doc / .rtf / .odt → Markdown。

这些格式二进制结构复杂，自己解析容易出错，常见做法是先转成 docx 再走 docx 流程。
这里用系统自带的 LibreOffice（soffice --headless）做转换。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from app.config import Settings
from app.core.exceptions import DependencyMissing, ParseFailed
from app.core.filetypes import DOC_EXTENSIONS, mime_for_extension
from app.core.limits import LEGACY_CONVERT_TIMEOUT_SECONDS
from app.core.offload import run_cpu
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile
from app.parsers.docx import DocxParser


def _kill_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    # 进程刚好自己退出时 kill() 会抛 ProcessLookupError，忽略即可
    with contextlib.suppress(ProcessLookupError):
        process.kill()


class LegacyDocParser(BaseParser):
    name = "legacy-doc"
    extensions = DOC_EXTENSIONS
    description = "老式 Word 格式：经 LibreOffice 转 docx 后复用 docx 解析"

    def __init__(self, settings: Settings | None = None) -> None:
        self._docx_parser = DocxParser()
        self._binary = shutil.which("soffice") or shutil.which("libreoffice")
        # 每个 soffice 子进程内存开销较大，独立 profile 解决了锁冲突，这里再限制数量。
        # 在 lifespan 的 running loop 里构造，与 OpenAIVisionClient 的信号量同一套路。
        limit = max(1, int(settings.lo_concurrency)) if settings is not None else 2
        self._lo_semaphore = asyncio.Semaphore(limit)
        self.lo_concurrency = limit

    async def parse(self, ctx: ParseContext, source: SourceFile) -> ParseResult:
        if not self._binary:
            raise DependencyMissing(
                "当前环境未检测到 LibreOffice，无法解析 "
                f"{source.extension} 文件；请安装 libreoffice 后重试"
            )

        # 输入文件可能落在 Windows/macOS Docker 挂载卷上，LibreOffice 在这类文件系统上
        # 直接打开容易触发文件锁/IO 问题；先复制到容器原生临时目录再转换。
        # 临时目录的创建 / 复制 / 递归删除都是阻塞 IO，放到工作线程里。
        tmp = await run_cpu(tempfile.mkdtemp, prefix="doc2md-legacy-")
        work_dir = Path(tmp)
        try:
            staged = work_dir / source.filename
            await run_cpu(shutil.copyfile, source.path, staged)
            async with self._lo_semaphore:
                converted = await self._convert(staged, work_dir)
            converted_source = SourceFile(
                path=converted,
                filename=f"{Path(source.filename).stem}.docx",
                extension=".docx",
                mime=mime_for_extension(".docx"),
                size=converted.stat().st_size,
            )
            result = await self._docx_parser.parse(ctx, converted_source)
        finally:
            await run_cpu(shutil.rmtree, work_dir, ignore_errors=True)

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
        # UserInstallation 必须落在容器原生、当前 uid 可写的文件系统（默认 ~/.config
        # 在「非 root + 无 passwd 条目」或 bind mount 上会初始化失败）。每次转换用
        # 独立 profile，避免并发时共用 profile 的锁冲突。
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
        # 最小运行环境：HOME/TMPDIR 指向容器内可写目录；USER/LOGNAME 给无 passwd
        # 条目的 uid 一个占位；LANG/LC_ALL 补 UTF-8 默认值。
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
            _stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=LEGACY_CONVERT_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError as exc:
            _kill_process(process)
            raise ParseFailed(
                f"LibreOffice 转换超时（>{LEGACY_CONVERT_TIMEOUT_SECONDS:g}s）"
            ) from exc
        except BaseException:
            # 整条转换被外层超时 / 客户端断连取消时，别把 soffice 留在后台
            _kill_process(process)
            raise

        if process.returncode != 0:
            message = stderr.decode("utf-8", errors="ignore").strip()[:300]
            raise ParseFailed(f"LibreOffice 转换失败：{message or process.returncode}")

        produced = sorted(out_dir.glob("*.docx"))
        if not produced:
            raise ParseFailed("LibreOffice 未产出 docx 文件")
        return produced[0]
