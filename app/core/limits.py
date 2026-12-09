"""跨模块共享的容量与超时常量。

放在这里是为了避免「装配层反向 import 接口层的私有常量」这类耦合：
接口层、应用装配、解析器都从同一个地方取上限。
"""

from __future__ import annotations

# 单次批量请求最多处理几个文件
MAX_BATCH_FILES = 10
# multipart 边界、表单字段等开销余量；Content-Length 粗筛时加在体积上限上
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
# 单个 LibreOffice 子进程转换的超时（秒）
LEGACY_CONVERT_TIMEOUT_SECONDS = 180.0
# 纯文本表格最多渲染多少行，防止超大 CSV 撑爆响应
MAX_TEXT_TABLE_ROWS = 5000
