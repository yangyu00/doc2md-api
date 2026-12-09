# doc2md-api

把「图片 + Word + PDF」统一解析为 Markdown 的 FastAPI 服务。上传一个文件，同步返回结构化 Markdown。

## 能力总览

| 输入类型 | 解析方式 | 是否调用视觉模型 |
| --- | --- | --- |
| `png` `jpg` `jpeg` `webp` `bmp` `gif` `tif` `tiff` `ico` `avif` | 图片 → Markdown；超长图自动切片后并发解析再拼接 | 是 |
| `docx` `docm` | 本地解析标题层级、列表、表格、加粗斜体、超链接；内嵌图片抽到 `assets/` 并由模型写说明 | 内嵌图片 |
| `doc` `rtf` `odt` `wps` | LibreOffice 转 docx 后复用 docx 解析 | 内嵌图片 |
| `pdf` | 有文本层的页本地抽取（按字号推断标题、识别表格），页内位图由模型写说明；无文本层的扫描页整页渲染后 OCR | 扫描页 + 文本页内嵌图片 |
| `txt` `md` `markdown` `csv` `tsv` `json` `log` `yaml` `yml` `html` `htm` `xml` | 本地直接转换；HTML 保留链接、图片、表格、代码块与列表层级 | 否 |

抽出来的图片统一落到本次请求的产物目录，Markdown 里以相对路径引用，并可通过 `/artifacts/...` 直接访问。

## 目录结构

```
doc2md-api/
├── app/
│   ├── main.py                # 应用装配：中间件、静态产物、全局异常处理
│   ├── runtime.py             # 类型化的应用运行时依赖（AppContext）
│   ├── middleware.py          # ASGI 中间件：请求体早拒、客户端断连降噪
│   ├── config.py              # 全部配置项（环境变量 / .env）
│   ├── schemas.py             # 接口出入参模型
│   ├── api/
│   │   ├── v1.py              # HTTP 路由与参数解析
│   │   └── conversion.py      # 单次转换编排、超时 / 清理 / 取消信号
│   ├── core/
│   │   ├── exceptions.py      # 业务异常体系（带 HTTP 状态码）
│   │   ├── filetypes.py       # 扩展名 / MIME / 文件头魔数识别（支持按字节嗅探）
│   │   ├── limits.py          # 跨模块共享的容量与超时常量
│   │   ├── logging.py         # 日志初始化
│   │   └── offload.py         # 有界线程池 + 协作式取消 + 在途限流
│   ├── parsers/
│   │   ├── base.py            # 解析器抽象、产物存储 ArtifactStore
│   │   ├── registry.py        # 扩展名 → 解析器 分派
│   │   ├── image.py           # 图片（含长图切片）
│   │   ├── docx.py            # Word 本地解析（含合并单元格逻辑网格还原）
│   │   ├── doc.py             # 老式 .doc 经 LibreOffice 转换
│   │   ├── pdf.py             # PDF 文本层 + 扫描页 OCR
│   │   ├── embedded_images.py # 内嵌图片占位登记与图注渲染（docx / pdf 共用）
│   │   └── text.py            # 纯文本类兜底（HTML 经 markdownify 结构化转换）
│   ├── services/
│   │   ├── vision.py          # 多模态模型客户端（OpenAI 兼容 / mock）
│   │   ├── captions.py        # 插图说明生成（去重 + 并发 + 失败降级）
│   │   └── prompts.py         # 全部提示词
│   └── utils/
│       ├── files.py           # 文件名、目录、体积工具
│       ├── imaging.py         # 图片解码与长图切片
│       └── markdown.py        # Markdown 表格渲染（docx / pdf / 纯文本共用）
├── scripts/
│   ├── make_samples.py        # 生成自测样例
│   └── fake_vlm_server.py     # 本地假模型，验证调用格式
├── tests/                     # 接口 / 清理 / 插图说明 / 线程卸载 / 并发 / 生命周期 / 解析质量自动化测试
│   ├── conftest.py            # 统一 sys.path 与默认模型 provider
│   └── support.py             # 共享的 make_app / ensure_samples
├── pyproject.toml             # ruff 静态检查规则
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

打开 <http://127.0.0.1:23345/docs> 可以直接在 Swagger 里试。健康检查返回 `status=ok`，并回显 `vision_provider` / `vision_model` / `supported_extensions` / `inflight_active` / `inflight_limit` / `inflight_wait_seconds`，可作为启动成功的判定信号：

```bash
curl http://127.0.0.1:23345/api/v1/health
```

### 用 Docker 跑

镜像有两种来源：由部署方另行提供的离线镜像包（`.tar`，未压缩），或从源码构建；之后统一用 `run.sh` 启动。`run.sh` 只检查镜像是否存在，不会自动 build、也不会自动 load。

```bash
docker load -i doc2md-api-image.tar      # 方式 a：离线镜像包由部署方提供，本仓库不含该文件（无需联网 build）
# docker build -t doc2md-api:latest .    # 方式 b：从源码构建
./run.sh
```

`run.sh` 用 `docker run` 起容器（非 root 运行、整目录挂载、端口取 `.env`）。完整说明见 `how_to_run.txt`。镜像内已装 LibreOffice（处理 `.doc`）与 Noto CJK 字体（中文不出方框）。

## 接口

### POST /api/v1/convert — 单文件转换

| 参数 | 位置 | 说明 |
| --- | --- | --- |
| `file` | form-data | 待解析文件，必填 |
| `format` | query | `json`（默认）返回结构化结果；`markdown` 直接返回 Markdown 正文（此模式不写 `output.md`，只保留解析必需的 source 与抽出的图片） |
| `describe_images` | query | 是否让视觉模型为文档内嵌图片生成一句说明；不传则用服务端 `DESCRIBE_EMBEDDED_IMAGES`（默认 `true`） |
| `max_tokens` | query | 单次模型调用最大输出长度，256~32768 |
| `timeout` | query | 本次转换总超时秒数，覆盖校验、落盘、解析、写产物全链路；不传则用 `REQUEST_TIMEOUT` |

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
  "total_ms": 1905,
  "markdown_url": "/artifacts/<request_id>/output.md",
  "source_url": "/artifacts/<request_id>/source/report.pdf"
}
```

### POST /api/v1/convert/batch — 多文件转换

同一个请求里上传多个文件（上限 10 个），并发解析、按上传顺序返回结果。单个文件失败（含未预期异常）不会影响其它文件：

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
| 413 | `file_too_large` | 请求体超过 `MAX_UPLOAD_MB` 对应字节数加 `MULTIPART_OVERHEAD_BYTES`（单文件），或超过 `MAX_UPLOAD_MB × MAX_BATCH_FILES` 加余量（batch）时由 ASGI 层按 `Content-Length` 早拒；单个文件超过 `MAX_UPLOAD_MB` 由路由层拒绝 |
| 415 | `unsupported_file_type` | 扩展名不支持或不在白名单内；单次批量文件数超过 `MAX_BATCH_FILES`（10）也返回此码 |
| 422 | `parse_failed` / `validation_error` | 文件解析失败 / 参数不合法 |
| 429 | `too_many_requests` | 在途转换数已达 `MAX_INFLIGHT`，排队超过 `INFLIGHT_WAIT_SECONDS` |
| 500 | `dependency_missing` | 缺 LibreOffice、python-docx 等运行依赖 |
| 502 | `upstream_model_error` | 多模态模型报错或持续返回空 |
| 504 | `conversion_timeout` | 整条转换超过 `REQUEST_TIMEOUT`（或本次请求传入的 `timeout`） |

## 配置项

全部配置都在 `.env`（或同名环境变量）里，完整清单见 `.env.example`。下表「默认值」指 `config.py` 的代码内置默认；仓库自带 `.env` 的实配值优先于代码内置默认，显式设置的环境变量再优先于 `.env`。常用的几个：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_PROVIDER` | `openai` | `openai` 走真实模型；`mock` / `dummy` / `null` / `off` 均走本地占位实现，用于无模型自测 |
| `LLM_BASE_URL` | `http://134.84.255.13:23471/v1` | OpenAI 兼容端点，指向 vLLM / Ollama / LM Studio / 云厂商网关均可；填到 `/v1` 或完整的 `/v1/chat/completions` 都能识别 |
| `LLM_MODEL` | `Qwen3-VL-8B-Instruct` | 模型名，原样传给服务端 |
| `LLM_CONCURRENCY` | `4` | 同时并发的模型请求数，长图切片与批量 PDF 会用到 |
| `CPU_WORKERS` | `min(4, CPU 核数)` | CPU 密集解析步骤的线程池上限；并发高时调小可压低 CPU / 内存峰值 |
| `MAX_INFLIGHT` | `8` | 同时在处理的「转换单元」上限（单文件算 1 个，batch 每个文件各 1 个），进程级总闸 |
| `INFLIGHT_WAIT_SECONDS` | `30` | 槽位占满时允许排队等待的秒数；设为 `0` 则立即返回 429 |
| `LO_CONCURRENCY` | `2` | 同时运行的 LibreOffice 子进程数，防止批量 `.doc` 打爆内存 |
| `PDF_OCR_WAVE_SIZE` | `4` | 扫描页 OCR 每波最多渲染几页（实际取与 `LLM_CONCURRENCY` 的较小值） |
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

`LLM_BASE_URL` / `LLM_API_KEY` 指向的多模态模型服务与凭据属外部依赖，取值与责任人由部署方提供；服务不可达或持续返回空时，视觉解析返回 502 `upstream_model_error`。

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

**文档里的插图怎么处理。** docx / pdf 的内嵌图片会被抽到本次请求的 `assets/` 下，并按解析顺序写进 Markdown；每张图默认再调用一次视觉模型，生成一句简短中文说明（提示词要求 60 字以内，服务端再做 120 字硬截断），呈现为「图片引用 + 斜体图注」：

```markdown
![图 1](assets/docx-image-001.png)

*图 1：一张流程图，展示文件从上传到 Markdown 输出的处理链路*
```

说明的生成是并发生成的（并发上限即 `LLM_CONCURRENCY`），并且在一篇文档内按内容去重——同一张图出现多次只调用一次模型。某张图调用失败不会中断整篇解析：该图只保留引用，原因记入响应的 `warnings`。响应 `meta` 里的 `images` 是抽出的图片总数，`described_images` 是成功生成说明的张数。

整条链路默认开启（`DESCRIBE_EMBEDDED_IMAGES=true`）。若只想要结构、不想付出模型开销，把它设为 `false`，或单次请求传 `describe_images=false`。

**HTML 为什么用真解析器。** 交给 `markdownify` 做 DOM 级转换：`<a>` → `[文字](地址)`、`<img>` → `![](src)`、`<table>` → Markdown 表格、`<pre><code class="language-python">` → 带语言标注的围栏代码块；`script` / `style` / `head` / `noscript` 先剥离，输出再做空白归一。`markdownify` 是可选依赖，未安装时自动降级到内置正则实现（能力较弱但服务不报错）。注意它写进了 `requirements.txt`，用 Docker 部署时需要重新 `docker build` 镜像才会带上。

**docx 合并单元格怎么处理。** `row.cells` 会把同一个合并单元格映射到多个网格位置，直接取 `.text` 会让内容重复出现、列数也对不齐。现在直接遍历底层 OOXML 的 `w:tr / w:tc`，读 `w:gridSpan`（横向合并）与 `w:vMerge`（纵向合并）重建逻辑网格：合并起始格保留内容，continue 格与 span 余格留空，各行列数保持对齐；异常表格结构自动回退到旧行为，不中断整篇解析。标准 Markdown 表格没有 colspan / rowspan，因此这里采用「**去重留白**」口径——内容不丢、结构对齐，但 Markdown 里看不出哪几格原本是合并的。若确实需要表达合并关系，只能输出内嵌 HTML 表格，那会破坏「统一纯 Markdown」的输出口径，当前未启用。

**为什么 .doc 要转一道。** 老式 `.doc` 是 OLE 复合文档，二进制结构复杂，自行解析容易出错。统一交给 LibreOffice 转成 docx 再走成熟的 docx 流程，结果更稳。

**CPU 重活为什么不占事件循环。** 图片解码与切片 PNG 编码、docx 段落/表格还原、PDF 打开与逐页文本抽取/表格识别/整页渲染、内嵌位图抽取、文件读写与 base64 编码，统一用 `asyncio.to_thread`（封装在 `app/core/offload.py` 的 `run_cpu`）放到工作线程执行。事件循环只负责调度和并发等待模型响应，一个 100 页 PDF 不会把其它请求卡住；PyMuPDF 的 `Document` 也只在同一个工作线程内创建与关闭，不跨线程共享。

应用启动时把当前事件循环的默认线程池换成有界的 `ThreadPoolExecutor`（大小由 `CPU_WORKERS` 控制，默认 `min(4, CPU 核数)`），因此 `run_cpu` 天然限流：并发请求再多，同时跑的 CPU 重活也有上限，不会把线程数和内存顶满。

**并发的三道闸互相独立。** 只限线程还不够：请求本身会堆积、子进程会失控、长 PDF 会一次性渲染出几十张整页 PNG。所以加了三层：

| 闸 | 配置 | 管什么 |
| --- | --- | --- |
| 在途总闸 | `MAX_INFLIGHT` / `INFLIGHT_WAIT_SECONDS` | 同时在处理的转换单元数；单文件算 1 个，batch 每个文件各算 1 个。占满时排队，超时返回 429 |
| CPU 线程池 | `CPU_WORKERS` | 图片解码、docx / pdf 本地解析、文件读写的工作线程数 |
| 模型并发 | `LLM_CONCURRENCY` | 同时在飞的模型请求数 |

另外两处按资源类型单独收口：`LO_CONCURRENCY` 限制 soffice 子进程数；PDF 扫描页按 `min(LLM_CONCURRENCY, PDF_OCR_WAVE_SIZE)` **分波**渲染并逐波送模型，渲染结果用完即释放，内存峰值只与波大小有关、与总页数无关。长图切片本来就有 `max_slices=12` 的硬上限，无需再分波。

`/api/v1/convert/batch` 使用 `asyncio.gather` 并发执行（保序，单项失败隔离，包括未预期异常也不会拖垮整批）；因为每个子任务都经过同一在途总闸，批量不会把进程压力放大。`GET /api/v1/health` 会回显 `inflight_active` / `inflight_limit` / `inflight_wait_seconds`，方便观察排队情况。注意这些上限都是**单进程**的：用 `uvicorn --workers 4` 起多进程时，实际总并发要乘以 worker 数。想压低资源峰值，调小 `MAX_INFLIGHT`、`CPU_WORKERS`、`LO_CONCURRENCY`、`PDF_OCR_WAVE_SIZE` 即可，代价是排队变长。

**一次请求的生命周期怎么收尾。** 限流解决「进多少」，还得解决「失败后留什么」：

- **超时覆盖整条编排**：`wait_for` 包住校验、类型嗅探、落盘、解析、写 `output.md`；超时返回 504 `conversion_timeout`。
- **统一清理孤儿目录**：只要不是「成功且 `KEEP_ARTIFACTS=true`」，本次 `request_id` 目录一律删除——解析失败、batch 单项失败、超时、客户端断连都不留半截文件。客户端断连按正常取消处理，不刷 500 堆栈。
- **协作式取消**：超时/断连时置位一个 `Cancellation` 信号（通过 contextvars 传递到 `asyncio.to_thread` 的工作线程）。同步长循环（逐页 / 逐块 / 逐片）与写盘前都插了 `check_cancelled()` 检查点，工作线程在下一个检查点提前返回，不再继续烧 CPU、也不往已清理的目录里写文件。注意这是协作式的，无法打断正在执行的 C 扩展调用（例如一次 `get_pixmap`），但能阻止后续步骤。
- **上传前置校验**：ASGI 层先按 `Content-Length` 粗筛请求体（超限直接 413，请求体不进 multipart 解析器），路由里再用 `UploadFile.size` 在 `file.read()` 之前精确拒绝超限文件，避免超大文件先占一份完整内存。类型嗅探改成直接从上传字节读取，确认扩展名在白名单内且能分派到解析器之后才落盘——不支持的文件连目录都不创建。
- **响应口径**：`elapsed_ms` 只算解析阶段，`total_ms` 为端到端耗时（含校验、落盘、写产物与清理）；`format=markdown` 与 `X-Total-Ms` 响应头也据此返回。`KEEP_ARTIFACTS=false` 时除 `markdown_url` / `source_url` 置空外，`assets[].url` 也一并置为 `null`，不再返回指向已删文件的地址。

另外，日志使用固定 logger 名 + `LoggerAdapter` 携带 `request_id`，并在停机时关闭 OpenAI 客户端连接池。

## 自测

```bash
# 1) 生成样例（图片 / 长图 / docx / 文本型 PDF / 含内嵌图片的 PDF / 扫描型 PDF）
python scripts/make_samples.py

# 2) 不依赖任何模型，跑通全链路（tests/conftest.py 默认把 provider 设为 mock）
python -m pytest -q

# 3) 静态检查：导入顺序、未用导入、可疑写法（规则见 pyproject.toml）
pip install ruff && ruff check app scripts tests

# 4) 想验证真实模型调用格式？起一个本地假模型
python -m uvicorn --app-dir scripts fake_vlm_server:app --port 9100 &
LLM_PROVIDER=openai LLM_BASE_URL=http://127.0.0.1:9100/v1 LLM_MODEL=test-vl \
  python -m pytest -q
```

`scripts/fake_vlm_server.py` 会把收到的 `model`、`temperature`、`max_tokens`、
图片 MIME 与字节数回显出来，用来确认 data URI 编码和消息结构符合 OpenAI 协议。

## 代码结构约定

- **路由与编排分离**：`app/api/v1.py` 只解析 HTTP 参数、组装响应；校验、落盘、分派、
  超时、清理、取消信号都在 `app/api/conversion.py`，可以单独测，也不用读一个巨型文件。
- **运行时依赖有类型**：`app/runtime.py` 的 `AppContext` 收拢配置、视觉客户端、注册表、
  在途限流器，取代散落在 `app.state` 上的动态属性，拼错字段静态检查就能发现。
- **单一真相源**：扩展名常量集中在 `filetypes.py`，各解析器的 `extensions` 直接引用，
  支持清单由注册表从实例派生；容量与超时常量集中在 `core/limits.py`，避免装配层反向
  引用接口层的私有常量；Markdown 表格渲染集中在 `utils/markdown.py`，docx / pdf / CSV 共用。
- **测试样板收敛**：`tests/conftest.py` 统一 `sys.path` 与默认 provider，`tests/support.py`
  提供 `make_app()` / `ensure_samples()`，各测试文件不再重复十几行环境准备代码。
- **设计约束**：后台清理任务用集合持有引用，防止被垃圾回收；`zip(...)` 统一加 `strict=True`，
  长度不一致直接暴露而不是静默截断。

## 扩展新格式

新增一种输入格式只需要三步：

1. 在 `app/core/filetypes.py` 的对应 `*_EXTENSIONS` 集合里登记扩展名，并补 MIME 映射；
2. 写一个继承 `BaseParser` 的类，实现 `async def parse(ctx, source) -> ParseResult`，
   需要模型时用 `ctx.vision.image_to_markdown(...)`，需要落盘用 `ctx.store.save_asset(...)`；
   CPU 密集的本地解析步骤请用 `await run_cpu(同步函数, ...)`（`app.core.offload`）包一层，
   不要直接写在 `async def parse` 里阻塞事件循环；若同步函数里有逐页/逐块的长循环，
   在循环内调用 `check_cancelled()`，让超时后的工作线程能提前停手；
3. 在 `app/parsers/registry.py` 的 `build_registry` 里把它加进列表。

## 已知限制

- 同步返回意味着大文件会长时间占住连接。超长 PDF 建议把 `REQUEST_TIMEOUT` 调大，或按章节拆分后调用；`MAX_INFLIGHT` 占满时排队，超过 `INFLIGHT_WAIT_SECONDS` 返回 429，`CPU_WORKERS` 限制同时执行的 CPU 任务数，超出的任务在线程池队列等待。限流是进程级的，多 worker 部署需按 worker 数折算；如需跨进程统一配额或削峰，请在外层加任务队列。
- docx 合并单元格按「去重留白」处理：内容不再重复、列数对齐，但纯 Markdown 表格无法表达 colspan / rowspan，合并关系本身会丢失。
- PDF 多栏排版（学术论文双栏）目前按块流顺序输出，不保证严格的栏间阅读顺序。
- `.doc` 解析依赖系统 LibreOffice；缺失时接口会明确返回 500 `dependency_missing`，而不是静默失败。
- 内嵌图片说明会为每张（去重后）插图增加一次模型调用，图文混排的长文档耗时随之上升；可用 `DESCRIBE_EMBEDDED_IMAGES=false`、`describe_images=false` 或调小 `PDF_IMAGE_MAX_PER_PAGE` 控制调用量。
- 超时后的工作线程取消是协作式的：只能停在下一个 `check_cancelled()` 检查点，无法抢占正在执行的 C 扩展调用（如单页高 DPI 渲染）。极端情况下线程会多跑一小段才释放 `CPU_WORKERS` 槽位。

## 产物与清理

每次转换会在 `WORK_DIR/artifacts/<request_id>/` 下落盘原始文件、`output.md` 和抽出的图片，清理方式三选一。后台定时清理仅在 `KEEP_ARTIFACTS=true` 且 `CLEANUP_INTERVAL_SECONDS>0` 时启动；`KEEP_ARTIFACTS=false` 时每次转换结束即删，不启动后台清理：

| 方式 | 配置 / 接口 | 行为 |
| --- | --- | --- |
| 定时自动清理（默认） | `ARTIFACT_TTL_HOURS=24`、`CLEANUP_INTERVAL_SECONDS=300` | 后台协程每 5 分钟扫描一次，删除修改时间超过 24 小时的请求目录；启动时先扫一轮，清掉上次进程的遗留产物 |
| 转换后立即删除 | `KEEP_ARTIFACTS=false` | 结果在响应体里返回后立刻删盘，`markdown_url` / `source_url` / `assets[].url` 均为 null；存在抽出图片时 `warnings` 中会提示产物已删除 |
| 主动删除 | `DELETE /api/v1/artifacts/{request_id}` | 按请求 ID 删除该次全部产物；不存在返回 `deleted=false`，非法 ID 不会触碰其它目录 |

把 `CLEANUP_INTERVAL_SECONDS` 设为 `0` 可完全关闭定时清理。删除只认符合请求 ID 格式（`YYYYMMDD-HHMMSS-xxxxxxxx`，批量子任务末尾可带 `-NN`）的直接子目录，其它文件一律不动。

```bash
curl -X DELETE http://127.0.0.1:23345/api/v1/artifacts/20261208-112030-a1b2c3d4
# {"request_id":"20261208-112030-a1b2c3d4","deleted":true}
```
