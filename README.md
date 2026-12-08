# doc2md-api

把「图片 + Word + PDF」统一解析为 Markdown 的 FastAPI 服务。上传一个文件，同步返回结构化 Markdown。

## 能力总览

| 输入类型 | 解析方式 | 是否调用视觉模型 |
| --- | --- | --- |
| `png` `jpg` `jpeg` `webp` `bmp` `gif` `tif` `tiff` `ico` `avif` | 图片 → Markdown；超长图自动切片后并发解析再拼接 | 是 |
| `docx` `docm` | 本地解析标题层级、列表、表格、加粗斜体、超链接；内嵌图片抽到 `assets/` 并由模型写说明 | 内嵌图片 |
| `doc` `rtf` `odt` `wps` | LibreOffice 转 docx 后复用 docx 解析 | 内嵌图片 |
| `pdf` | 有文本层的页本地抽取（按字号推断标题、识别表格），页内位图由模型写说明；无文本层的扫描页整页渲染后 OCR | 扫描页 + 文本页内嵌图片 |
| `txt` `md` `csv` `tsv` `json` `yaml` `html` `xml` | 本地直接转换 | 否 |

抽出来的图片统一落到本次请求的产物目录，Markdown 里以相对路径引用，并可通过 `/artifacts/...` 直接访问。

## 目录结构

```
doc2md-api/
├── app/
│   ├── main.py                # 应用装配、全局异常处理、静态产物挂载
│   ├── config.py              # 全部配置项（环境变量 / .env）
│   ├── schemas.py             # 接口出入参模型
│   ├── api/v1.py              # HTTP 路由与单次转换编排
│   ├── core/
│   │   ├── exceptions.py      # 业务异常体系（带 HTTP 状态码）
│   │   ├── filetypes.py       # 扩展名 / MIME / 文件头魔数识别
│   │   └── logging.py         # 日志初始化
│   ├── parsers/
│   │   ├── base.py            # 解析器抽象、产物存储 ArtifactStore
│   │   ├── registry.py        # 扩展名 → 解析器 分派
│   │   ├── image.py           # 图片（含长图切片）
│   │   ├── docx.py            # Word 本地解析
│   │   ├── doc.py             # 老式 .doc 经 LibreOffice 转换
│   │   ├── pdf.py             # PDF 文本层 + 扫描页 OCR
│   │   ├── embedded_images.py # 内嵌图片占位登记与图注渲染（docx / pdf 共用）
│   │   └── text.py            # 纯文本类兜底
│   ├── services/
│   │   ├── vision.py          # 多模态模型客户端（OpenAI 兼容 / mock）
│   │   ├── captions.py        # 插图说明生成（去重 + 并发 + 失败降级）
│   │   └── prompts.py         # 全部提示词
│   └── utils/                 # 文件名、图片切片等工具
├── scripts/
│   ├── make_samples.py        # 生成自测样例
│   └── fake_vlm_server.py     # 本地假模型，验证调用格式
├── tests/                     # 接口 / 清理 / 插图说明自动化测试（默认 mock，无需模型）
├── requirements.txt
├── .env.example
├── Dockerfile
├── run.sh                     # docker run 启动入口（见 how_to_run.txt）
└── how_to_run.txt             # run.sh 使用说明（挂载 / 权限 / 配置生效）
```

## 快速开始

```bash
cd doc2md-api

# 1) 安装依赖
pip install -r requirements.txt

# 2) 准备配置
#    仓库已自带 .env（端口 23345、模型地址与密钥均已填好，可直接使用）
#    如需自建模板：cp .env.example .env，再编辑 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL

# 3) 启动（两种方式等价）
uvicorn app.main:app --host 0.0.0.0 --port 23345 --reload
# 或： python -m app
```

打开 <http://127.0.0.1:23345/docs> 可以直接在 Swagger 里试。健康检查：

```bash
curl http://127.0.0.1:23345/api/v1/health
```

### 用 Docker 跑

镜像有两种来源：手动加载离线镜像包（`.tar`，未压缩），或从源码构建；之后统一用 `run.sh` 启动。`run.sh` 只检查镜像是否存在，不会自动 build、也不会自动 load。

```bash
docker load -i doc2md-api-image.tar      # 方式 a：离线镜像包（无需联网 build）
# docker build -t doc2md-api:latest .    # 方式 b：从源码构建
./run.sh
```

`run.sh` 用 `docker run` 起容器（非 root 运行、整目录挂载、端口取 `.env`）。完整说明见 `how_to_run.txt`。镜像内已装 LibreOffice（处理 `.doc`）与 Noto CJK 字体（中文不出方框）。

## 接口

### POST /api/v1/convert — 单文件转换

| 参数 | 位置 | 说明 |
| --- | --- | --- |
| `file` | form-data | 待解析文件，必填 |
| `format` | query | `json`（默认）返回结构化结果；`markdown` 直接返回 Markdown 正文 |
| `describe_images` | query | 是否让视觉模型为文档内嵌图片生成一句说明；不传则用服务端 `DESCRIBE_EMBEDDED_IMAGES`（默认 `true`） |
| `max_tokens` | query | 单次模型调用最大输出长度，256~32768 |
| `timeout` | query | 本次解析超时秒数，不传则用 `REQUEST_TIMEOUT` |

```bash
# 结构化结果
curl -X POST http://127.0.0.1:23345/api/v1/convert \
  -F "file=@report.pdf"

# 只要 Markdown 正文
curl -X POST "http://127.0.0.1:23345/api/v1/convert?format=markdown" \
  -F "file=@scan.png" -o out.md

# 默认即为文档插图生成说明；若要本次关闭，显式传 false
curl -X POST "http://127.0.0.1:23345/api/v1/convert?describe_images=false" \
  -F "file=@contract.docx"
```

JSON 响应字段：

```json
{
  "request_id": "20261208-111755-6ab024f8",
  "filename": "report.pdf",
  "extension": ".pdf",
  "mime_type": "application/pdf",
  "parser": "pdf",
  "vision_provider": "openai-compatible",
  "vision_model": "qwen2.5-vl-7b-instruct",
  "markdown": "# 标题\n\n正文……",
  "assets": [
    {"name": "pdf-p1-image-001.png", "path": "assets/pdf-p1-image-001.png",
     "url": "/artifacts/<request_id>/assets/pdf-p1-image-001.png",
     "mime": "image/png", "size": 41833}
  ],
  "meta": {"pages": 3, "scanned_pages": 1, "text_pages": 2},
  "warnings": [],
  "elapsed_ms": 1832,
  "markdown_url": "/artifacts/<request_id>/output.md",
  "source_url": "/artifacts/<request_id>/source/report.pdf"
}
```

### POST /api/v1/convert/batch — 多文件转换

同一个请求里上传多个文件（上限 10 个），逐个解析。单个文件失败不会影响其它文件：

```bash
curl -X POST http://127.0.0.1:23345/api/v1/convert/batch \
  -F "files=@a.png" -F "files=@b.docx" -F "files=@c.pdf"
```

### GET /api/v1/health、GET /api/v1/supported

分别用于健康检查和查询当前支持的扩展名与解析器清单。

### DELETE /api/v1/artifacts/{request_id} — 删除单次产物

按转换响应里的 `request_id` 删除该次落盘的原始文件、Markdown 和抽出的图片，详见下文「产物与清理」。

### 错误码

| 状态码 | `error` | 含义 |
| --- | --- | --- |
| 400 | `empty_upload` | 上传了空文件 |
| 413 | `file_too_large` | 超过 `MAX_UPLOAD_MB` |
| 415 | `unsupported_file_type` | 扩展名不支持或不在白名单内 |
| 422 | `parse_failed` / `validation_error` | 文件解析失败 / 参数不合法 |
| 500 | `dependency_missing` | 缺 LibreOffice、python-docx 等运行依赖 |
| 502 | `upstream_model_error` | 多模态模型报错或持续返回空 |
| 504 | `conversion_timeout` | 超过 `REQUEST_TIMEOUT` |

## 配置项

全部配置都在 `.env`（或同名环境变量）里，完整清单见 `.env.example`。常用的几个：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_PROVIDER` | `openai` | `openai` 走真实模型；`mock` 为本地占位实现，用于无模型自测 |
| `LLM_BASE_URL` | `http://134.84.255.13:23471/v1` | OpenAI 兼容端点，指向 vLLM / Ollama / LM Studio / 云厂商网关均可；填到 `/v1` 或完整的 `/v1/chat/completions` 都能识别 |
| `LLM_MODEL` | `Qwen3-VL-8B-Instruct` | 模型名，原样传给服务端 |
| `LLM_CONCURRENCY` | `4` | 同时并发的模型请求数，长图切片与批量 PDF 会用到 |
| `IMAGE_MAX_EDGE` | `1568` | 送模型前图片最长边上限；超过则切片 |
| `IMAGE_SLICE_OVERLAP` | `0.12` | 相邻切片的重叠比例 |
| `PDF_TEXT_MIN_CHARS` | `30` | 单页文本少于该值判定为扫描页 |
| `PDF_RENDER_DPI` | `200` | 扫描页渲染分辨率，`300` 更清晰但更慢 |
| `PDF_IMAGE_MAX_PER_PAGE` | `5` | 每页最多抽取并写说明的内嵌图片数 |
| `DESCRIBE_EMBEDDED_IMAGES` | `true` | 是否为 docx / pdf 的每张内嵌图片调用视觉模型生成说明 |
| `IMAGE_CAPTION_MAX_TOKENS` | `200` | 单张插图说明的最大输出长度 |
| `MAX_UPLOAD_MB` | `50` | 单文件体积上限 |
| `REQUEST_TIMEOUT` | `600` | 单次转换总超时（秒） |
| `ALLOWED_EXTENSIONS` | 空 | 逗号分隔的白名单，留空表示使用内置全集 |

对接本地 Ollama 的例子：

```bash
LLM_PROVIDER=openai
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_API_KEY=ollama
LLM_MODEL=qwen2.5vl:7b
```

## 解析策略说明

**图片为什么切片。** 长截图整张送进视觉模型时，模型常常只认真读开头、后文大段丢失。所以超过 `IMAGE_MAX_EDGE` 的图会沿最长边切片，相邻片重叠 12%，逐片并发调用后按顺序拼接；切片提示词里明确要求「接续上一片、不要重复开头」，跨片的段落和表格才能对齐。

**PDF 为什么逐页判断。** 一个 PDF 里经常混着文本页和扫描页。本服务先看每页能抽出多少字符：够多就走本地文本抽取（按字号中位数推断标题层级、用内置表格识别还原表结构），不够就把整页渲染成图交给视觉模型。这样既避免了对文本页做无谓的 OCR，也不会在扫描页上丢失内容。

**文档里的插图怎么处理。** docx / pdf 的内嵌图片会被抽到本次请求的 `assets/` 下，并按解析顺序写进 Markdown；每张图默认再调用一次视觉模型，生成一句不超过 60 字的中文说明，呈现为「图片引用 + 斜体图注」：

```markdown
![图 1](assets/docx-image-001.png)

*图 1：一张流程图，展示文件从上传到 Markdown 输出的处理链路*
```

说明的生成是并发生成的（并发上限即 `LLM_CONCURRENCY`），并且在一篇文档内按内容去重——同一张图出现多次只调用一次模型。某张图调用失败不会中断整篇解析：该图只保留引用，原因记入响应的 `warnings`。响应 `meta` 里的 `images` 是抽出的图片总数，`described_images` 是成功生成说明的张数。

整条链路默认开启（`DESCRIBE_EMBEDDED_IMAGES=true`）。若只想要结构、不想付出模型开销，把它设为 `false`，或单次请求传 `describe_images=false`。

**为什么 .doc 要转一道。** 老式 `.doc` 是 OLE 复合文档，二进制结构复杂，自行解析容易出错。统一交给 LibreOffice 转成 docx 再走成熟的 docx 流程，结果更稳。

## 自测

```bash
# 1) 生成样例（图片 / 长图 / docx / 文本型 PDF / 含内嵌图片的 PDF / 扫描型 PDF）
python scripts/make_samples.py

# 2) 不依赖任何模型，跑通全链路
LLM_PROVIDER=mock python -m pytest -q

# 3) 想验证真实模型调用格式？起一个本地假模型
python -m uvicorn --app-dir scripts fake_vlm_server:app --port 9100 &
LLM_PROVIDER=openai LLM_BASE_URL=http://127.0.0.1:9100/v1 LLM_MODEL=test-vl \
  python -m pytest -q
```

`scripts/fake_vlm_server.py` 会把收到的 `model`、`temperature`、`max_tokens`、
图片 MIME 与字节数回显出来，用来确认 data URI 编码和消息结构符合 OpenAI 协议。

## 扩展新格式

新增一种输入格式只需要三步：

1. 在 `app/core/filetypes.py` 里登记扩展名与 MIME；
2. 写一个继承 `BaseParser` 的类，实现 `async def parse(ctx, source) -> ParseResult`，
   需要模型时用 `ctx.vision.image_to_markdown(...)`，需要落盘用 `ctx.store.save_asset(...)`；
3. 在 `app/parsers/registry.py` 的 `build_registry` 里把它加进列表。

## 已知限制

- 同步返回意味着大文件会长时间占住连接。超长 PDF 建议把 `REQUEST_TIMEOUT` 调大，或按章节拆分后调用；如需高并发请在外层加任务队列。
- docx 表格的合并单元格会退化成重复文本（`w:gridSpan` / `w:vMerge` 未做展开）。
- PDF 多栏排版（学术论文双栏）目前按块流顺序输出，不保证严格的栏间阅读顺序。
- `.doc` 解析依赖系统 LibreOffice；缺失时接口会明确返回 500 `dependency_missing`，而不是静默失败。
- 内嵌图片说明会为每张（去重后）插图增加一次模型调用，图文混排的长文档耗时随之上升；可用 `DESCRIBE_EMBEDDED_IMAGES=false`、`describe_images=false` 或调小 `PDF_IMAGE_MAX_PER_PAGE` 控制调用量。

## 产物与清理

每次转换会在 `WORK_DIR/artifacts/<request_id>/` 下落盘原始文件、`output.md` 和抽出的图片，清理方式三选一：

| 方式 | 配置 / 接口 | 行为 |
| --- | --- | --- |
| 定时自动清理（默认） | `ARTIFACT_TTL_HOURS=24`、`CLEANUP_INTERVAL_SECONDS=300` | 后台协程每 5 分钟扫描一次，删除修改时间超过 24 小时的请求目录；启动时先扫一轮，清掉上次进程的遗留产物 |
| 转换后立即删除 | `KEEP_ARTIFACTS=false` | 结果在响应体里返回后立刻删盘，`markdown_url`/`source_url` 为 null，warnings 中会提示资源 URL 不可访问 |
| 主动删除 | `DELETE /api/v1/artifacts/{request_id}` | 按请求 ID 删除该次全部产物；不存在返回 `deleted=false`，非法 ID 不会触碰其它目录 |

把 `CLEANUP_INTERVAL_SECONDS` 设为 `0` 可完全关闭定时清理。删除只认符合请求 ID 格式（`YYYYMMDD-HHMMSS-xxxxxxxx`）的直接子目录，其它文件一律不动。

```bash
curl -X DELETE http://127.0.0.1:23345/api/v1/artifacts/20261208-112030-a1b2c3d4
# {"request_id":"20261208-112030-a1b2c3d4","deleted":true}
```
