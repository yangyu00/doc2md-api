"""解析器注册表：按扩展名分派到具体解析器。"""

from __future__ import annotations

from typing import Any

from app.config import Settings
from app.parsers.base import BaseParser, ParseContext, ParseResult, SourceFile


class ParserRegistry:
    """扩展名 → 解析器 的映射表。"""

    def __init__(self, parsers: list[BaseParser]) -> None:
        self._parsers = list(parsers)
        self._by_extension: dict[str, BaseParser] = {}
        for parser in self._parsers:
            for extension in parser.extensions:
                normalized = extension.lower()
                if normalized in self._by_extension:
                    raise ValueError(f"扩展名 {normalized} 被多个解析器占用")
                self._by_extension[normalized] = parser

    @property
    def parsers(self) -> tuple[BaseParser, ...]:
        return tuple(self._parsers)

    def resolve(self, extension: str) -> BaseParser | None:
        return self._by_extension.get(extension.lower())

    def supported_extensions(self) -> list[str]:
        return sorted(self._by_extension)

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "parser": parser.name,
                "description": parser.description,
                "extensions": sorted(parser.extensions),
            }
            for parser in self._parsers
        ]

    async def parse(
        self, ctx: ParseContext, source: SourceFile
    ) -> tuple[BaseParser | None, ParseResult | None]:
        """返回 (命中的解析器, 结果)；未命中时两者都为 None。"""
        parser = self.resolve(source.extension)
        if parser is None:
            return None, None
        return parser, await parser.parse(ctx, source)


def build_registry(settings: Settings) -> ParserRegistry:
    """构造默认解析器集合。"""
    # 延迟导入，避免模块相互引用
    from app.parsers.doc import LegacyDocParser
    from app.parsers.docx import DocxParser
    from app.parsers.image import ImageParser
    from app.parsers.pdf import PdfParser
    from app.parsers.text import TextParser

    return ParserRegistry(
        [
            ImageParser(),
            PdfParser(),
            DocxParser(),
            LegacyDocParser(),
            TextParser(),
        ]
    )
