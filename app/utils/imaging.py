"""图片解码、背景合成与长图切片。

视觉模型对单张图片的分辨率与长宽比都比较敏感：长截图直接整张送进去，
模型往往只顾开头、后文严重丢失。这里统一按最长边切片，并保留少量重叠，
保证跨片的段落和表格不被截断。
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageFile

# 容忍部分下载不完整的图片
ImageFile.LOAD_TRUNCATED_IMAGES = True
# 放宽像素上限，扫描件动辄上亿像素
Image.MAX_IMAGE_PIXELS = 400_000_000

_WHITE = (255, 255, 255)


@dataclass(frozen=True)
class SliceBox:
    """一次裁剪的区域（左上闭、右下开）。"""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


def load_image(data: bytes) -> tuple[Image.Image, dict[str, Any]]:
    """解码图片字节，返回 (RGB 图像, 元信息)。

    多帧图片（gif / 多页 tiff）只取第一帧，并在元信息里记录总帧数。
    """
    with Image.open(io.BytesIO(data)) as raw:
        meta: dict[str, Any] = {
            "source_mode": raw.mode,
            "source_size": list(raw.size),
            "frames": int(getattr(raw, "n_frames", 1) or 1),
            "format": raw.format or "",
        }
        raw.seek(0)
        frame = raw.copy()
    return flatten_alpha(frame), meta


def flatten_alpha(image: Image.Image, background: tuple[int, int, int] = _WHITE) -> Image.Image:
    """把带透明通道的图片铺到白底上，避免模型看到一片黑。"""
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, background)
        canvas.paste(rgba, mask=rgba.split()[-1])
        return canvas
    return image.convert("RGB")


def plan_slices(
    width: int,
    height: int,
    max_edge: int,
    overlap_ratio: float = 0.12,
    max_slices: int = 12,
) -> list[SliceBox]:
    """规划裁剪区域。

    - 最长边不超过 max_edge：整图一片。
    - 超过：沿最长边切分，相邻片重叠 overlap_ratio，避免切断段落。
    - 片数超过 max_slices：自动放大步长，把总片数压回上限。
    """
    whole = SliceBox(0, 0, width, height)
    if max_edge <= 0 or width <= 0 or height <= 0:
        return [whole]

    longest, length, vertical = (height, height, True) if height >= width else (width, width, False)
    if longest <= max_edge:
        return [whole]

    overlap_ratio = min(max(overlap_ratio, 0.0), 0.3)
    overlap = int(max_edge * overlap_ratio)
    step = max(1, max_edge - overlap)

    estimated = math.ceil((length - max_edge) / step) + 1
    if estimated > max_slices > 1:
        step = max(1, math.ceil((length - max_edge) / (max_slices - 1)))

    boxes: list[SliceBox] = []
    start = 0
    while True:
        end = min(start + max_edge, length)
        # 末尾剩得太少就并进上一片，避免产生一条无意义的碎片
        if boxes and (end - start) < max_edge // 3:
            previous = boxes[-1]
            boxes[-1] = (
                SliceBox(previous.left, previous.top, previous.right, height)
                if vertical
                else SliceBox(previous.left, previous.top, width, previous.bottom)
            )
            break

        boxes.append(
            SliceBox(0, start, width, end) if vertical else SliceBox(start, 0, end, height)
        )
        if end >= length:
            break
        start += step

    return boxes


def render_slice(image: Image.Image, box: SliceBox, fmt: str = "PNG") -> bytes:
    """按裁剪框输出图片字节，统一 PNG，避免 jpeg 二次压缩损失文字边缘。"""
    cropped = image.crop((box.left, box.top, box.right, box.bottom))
    buffer = io.BytesIO()
    if fmt.upper() == "JPEG":
        cropped.convert("RGB").save(buffer, format="JPEG", quality=92)
    else:
        cropped.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


def downscale(image: Image.Image, max_edge: int) -> Image.Image:
    """等比缩放到最长边不超过 max_edge；不放大。"""
    longest = max(image.size)
    if max_edge <= 0 or longest <= max_edge:
        return image
    ratio = max_edge / float(longest)
    target = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))
    return image.resize(target, Image.LANCZOS)


def to_png_bytes(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()
