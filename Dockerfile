FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# libreoffice-writer：解析 .doc / .rtf / .odt 时需要
# fonts-noto-cjk：保证视觉模型渲染页与中文输出不出现方框
RUN apt-get update && apt-get install -y --no-install-recommends \
        libreoffice-writer \
        fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 用 run.sh 启动时，整个项目目录会以 bind mount 挂到 /app，覆盖这里 COPY 的内容：
# 改 .env / app/*.py / scripts 后 docker restart 即生效，无需重新 build。
# 但 pip 依赖装在这一层，改 requirements.txt 必须重新 build 镜像。
COPY app ./app
COPY scripts ./scripts

# 容器内产物默认写到 /app/data（= .env 的 WORK_DIR=./data，由 config.py 解析成绝对路径）。
# 先创建好目录，直接 docker run 镜像（不挂载）时也能写产物。
RUN mkdir -p /app/data/artifacts

# 镜像默认以非 root(uid=1000) 运行：容器里不再有 root 权限。
# 用 run.sh 启动时会被 --user <宿主机uid>:<gid> 覆盖，让 bind mount 写出的文件
# 属主与宿主机当前用户一致（数字 uid 无需 passwd 条目，不依赖 useradd）。
USER 1000:1000

EXPOSE 23345

# 业务配置（WORK_DIR / HOST / PORT 等）全部来自挂载进来的 /app/.env，
# config.py 在每次进程启动时读取，因此这里刻意不写死，避免环境变量固化后
# docker restart 改 .env 不生效。健康检查同样从 .env 读端口。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; from app.config import get_settings; p=get_settings().port; urllib.request.urlopen(f'http://127.0.0.1:{p}/api/v1/health')"

# 统一入口：python -m app 会读取 /app/.env 的 HOST/PORT 后启动 uvicorn。
# 这样端口完全由 .env 控制，改 .env + docker restart 即可换端口，无需重建镜像。
CMD ["python", "-m", "app"]
