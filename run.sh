#!/usr/bin/env bash
# doc2md-api：用 docker run 启动，本脚本是唯一的容器启动入口。
# 详细用法见同目录的 how_to_run.txt。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

IMAGE="${IMAGE:-doc2md-api:latest}"
NAME="${NAME:-doc2md-api}"

# 容器以「宿主机当前用户」的 uid/gid 运行：bind mount 按数字 uid 判权，
# 这样容器写出的 data/ 产物属主就是宿主机当前用户，不用 sudo 就能随便改/删。
# 可用 RUN_UID / RUN_GID 显式覆盖（例如部署账号与登录账号不同时）。
RUN_UID="${RUN_UID:-$(id -u)}"
RUN_GID="${RUN_GID:-$(id -g)}"

# 服务端口 = 容器内监听端口（config.py 读挂载进来的 /app/.env） + 宿主机映射端口，两者保持一致。
# 优先级：显式 PORT 环境变量 > .env 里的 PORT > 默认 23345。
_env_port() {
  [ -f "$ROOT_DIR/.env" ] || return 0
  grep -E '^[[:space:]]*PORT[[:space:]]*=' "$ROOT_DIR/.env" 2>/dev/null \
    | tail -n 1 | cut -d= -f2 | tr -d '[:space:]'
}
PORT="${PORT:-$(_env_port)}"
PORT="${PORT:-23345}"

if [ "$RUN_UID" = "0" ]; then
  echo "警告：当前以 root(uid=0) 启动，容器内进程仍是 root，" >&2
  echo "      写出的 data/ 产物属主会是 root，宿主机清理时可能仍需 sudo。" >&2
  echo "      建议用普通用户执行 ./run.sh，或显式指定 RUN_UID=<uid> RUN_GID=<gid>。" >&2
fi

if [ ! -f .env ]; then
  echo "缺少 .env，请先执行：cp .env.example .env 并按实际环境填写" >&2
  exit 1
fi
# 镜像由使用者自行准备，本脚本只做「存在性检查」，不做自动 build、也不自动 load 镜像包。
# 事前手动准备（二选一）：
#   a) 加载离线镜像包：docker load -i doc2md-api-image.tar
#   b) 从源码构建：    docker build -t doc2md-api:latest .
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "镜像 $IMAGE 不存在。请先手动准备镜像（二选一）：" >&2
  echo "  a) 加载离线镜像包：docker load -i doc2md-api-image.tar" >&2
  echo "  b) 从源码构建：    docker build -t $IMAGE ." >&2
  exit 1
fi

# 非 root 进程必须能写挂载目录；先自检，避免容器起来后写产物失败却只记在日志里。
_check_writable() {
  local d="$1" probe="$1/.write_probe.$$"
  # 实际写一个探针文件（比 test -w 更贴近容器真实行为，也能识别只读挂载 / ACL 拒绝）
  if ! (umask 022; : > "$probe") 2>/dev/null; then
    echo "目录不可写: $d (uid=$RUN_UID)" >&2
    echo "一次性修复：sudo chown -R $RUN_UID:$RUN_GID $ROOT_DIR" >&2
    exit 1
  fi
  rm -f "$probe" 2>/dev/null || true
}
_check_writable "$ROOT_DIR"
mkdir -p data
_check_writable "$ROOT_DIR/data"

# 旧版 root 容器留下的产物属主是 root，非 root 进程改不动、也删不掉。
if [ "$RUN_UID" != "0" ]; then
  stale="$(find data -mindepth 1 ! -user "$RUN_UID" -print -quit 2>/dev/null || true)"
  if [ -n "$stale" ]; then
    echo "检测到旧版 root 生成的产物: $stale" >&2
    echo "非 root 容器无法改写它。一次性修复：sudo chown -R $RUN_UID:$RUN_GID data" >&2
    exit 1
  fi
fi

# 整个项目挂进 /app：宿主机改 .env / app/*.py / scripts 后，docker restart 即生效，
# 不需要重新 build 镜像。
# 注意：这里刻意不用 --env-file .env —— 它只在「创建容器」时把内容固化进环境变量，
# docker restart 不会重读，且优先级高于 config.py 读 /app/.env，会导致改配置不生效。
# 去掉后由 config.py 在每次进程启动时读挂载进来的 /app/.env（restart = 新进程）。
# 代码、.env、scripts 以宿主机挂载为准；只有 requirements.txt 变更才需要重新 build。
MOUNT=(-v "$ROOT_DIR:/app")
# --user 用数字 uid/gid，容器内没有对应 passwd 条目时把 HOME 指到 /tmp，
# 避免 LibreOffice 等想写 ~/.config 失败；不影响 config.py 读取 /app/.env。
RUN_AS=(--user "$RUN_UID:$RUN_GID" -e HOME=/tmp)

# 不带参数：启动常驻 HTTP 服务（CMD 为 python -m app，监听 .env 里的 PORT）。
if [ "$#" -eq 0 ]; then
  if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
    echo "容器 $NAME 已存在。如需重建，请先执行：docker rm -f $NAME" >&2
    exit 1
  fi
  exec docker run -dit \
    --name "$NAME" \
    --restart unless-stopped \
    --security-opt seccomp=unconfined \
    -p "${PORT}:${PORT}" \
    "${MOUNT[@]}" \
    "${RUN_AS[@]}" \
    "$IMAGE"
fi

# 带参数：一次性容器执行指定命令（跑测试 / 生成样例 / 自检），退出后自动删除。
# 同样挂载整个项目、同样非 root，保证手动任务与常驻服务用的是同一份代码/配置/属主。
# 一次性任务不做端口映射，避免与已在运行的常驻服务抢占宿主端口。
exec docker run --rm \
  --security-opt seccomp=unconfined \
  "${MOUNT[@]}" \
  "${RUN_AS[@]}" \
  "$IMAGE" "$@"
