#!/usr/bin/env bash
# 漫匣 ComicBox 一键部署脚本（本地构建 / 指定镜像）
# 用法： bash install.sh -p 访问密码 -d /path/to/comic -w /path/to/photo
set -euo pipefail

PASSWORD=""
PORT=7788
MEDIA_DIR=""
PHOTO_DIR=""
DATA_DIR=""
NAME="comicbox"
IMAGE=""
TZ_VALUE="Asia/Shanghai"
COMPOSE_FILE="docker-compose.comicbox.yml"
EXTRA_MOUNTS=()

usage() {
  cat <<'EOF'
漫匣 ComicBox 一键部署

参数：
  -p  访问密码（不填则随机生成并打印）
  -P  Web 端口（默认 7788）
  -d  宿主机漫画目录（默认 ./comic）
  -w  宿主机写真目录（默认 ./photo）
  -c  数据目录（默认 ./data）
  -n  容器名称（默认 comicbox）
  -i  使用已有镜像（如 yourname/comicbox:latest），填写后跳过本地构建
  -v  额外目录挂载，格式 宿主机路径:容器路径[:ro]，可重复使用；
      宿主机目录不存在时会自动创建并加入扫描根目录
      例： -v /nas/comic2:/comic2:ro -v /nas/books:/books:ro
  -t  时区（默认 Asia/Shanghai）
  -h  显示帮助
EOF
}

while getopts "p:P:d:w:c:n:i:v:t:h" opt; do
  case "$opt" in
    p) PASSWORD="$OPTARG" ;;
    P) PORT="$OPTARG" ;;
    d) MEDIA_DIR="$OPTARG" ;;
    w) PHOTO_DIR="$OPTARG" ;;
    c) DATA_DIR="$OPTARG" ;;
    n) NAME="$OPTARG" ;;
    i) IMAGE="$OPTARG" ;;
    v) EXTRA_MOUNTS+=("$OPTARG") ;;
    t) TZ_VALUE="$OPTARG" ;;
    h) usage; exit 0 ;;
    *) usage; exit 1 ;;
  esac
done

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [ -z "$MEDIA_DIR" ]; then MEDIA_DIR="$ROOT_DIR/comic"; fi
if [ -z "$PHOTO_DIR" ]; then PHOTO_DIR="$ROOT_DIR/photo"; fi
if [ -z "$DATA_DIR" ]; then DATA_DIR="$ROOT_DIR/data"; fi
if [ -z "$PASSWORD" ]; then
  PASSWORD="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 12)"
  echo "未指定密码，已生成随机密码：$PASSWORD"
fi

mkdir -p "$MEDIA_DIR" "$PHOTO_DIR" "$DATA_DIR"

# 额外挂载：自动创建宿主机目录，并加入扫描根目录
VOLUME_LINES=""
ROOT_PATHS="/comic:/photo"
if [ ${#EXTRA_MOUNTS[@]} -gt 0 ]; then
  for mount in "${EXTRA_MOUNTS[@]}"; do
    host="${mount%%:*}"
    rest="${mount#*:}"
    cpath="${rest%%:*}"
    case "$host" in
      "~/"*) host="$HOME/${host#\~/}" ;;
    esac
    if [ -z "$host" ] || [ -z "$cpath" ] || [ "$host" = "$mount" ]; then
      echo "忽略无效挂载参数：$mount（应为 宿主机路径:容器路径）" >&2
      continue
    fi
    mkdir -p "$host"
    VOLUME_LINES="${VOLUME_LINES}      - \"${host}:${cpath}${rest#"$cpath"}\""$'\n'
    case ":${ROOT_PATHS}:" in
      *":${cpath}:"*) ;;
      *) ROOT_PATHS="${ROOT_PATHS}:${cpath}" ;;
    esac
  done
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "未检测到 Docker，正在安装…"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
  else
    wget -qO- https://get.docker.com | sh
  fi
  systemctl enable --now docker || true
fi

if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
else
  echo "未找到 docker compose，请先安装 Docker Compose 插件" >&2
  exit 1
fi

cat > "$COMPOSE_FILE" <<EOF
services:
  ${NAME}:
$(if [ -n "$IMAGE" ]; then echo "    image: ${IMAGE}"; else echo "    build: ."; echo "    image: comicbox:latest"; fi)
    container_name: ${NAME}
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    ports:
      - "${PORT}:7788"
    environment:
      TZ: ${TZ_VALUE}
      COMIC_PASSWORD: "${PASSWORD}"
      COMIC_PORT: "7788"
      COMIC_DATA: /data
      COMIC_ROOTS: "${ROOT_PATHS}"
    volumes:
      - "${DATA_DIR}:/data"
      - "${MEDIA_DIR}:/comic"
      - "${PHOTO_DIR}:/photo"
${VOLUME_LINES}
EOF

if [ -n "$IMAGE" ]; then
  $DC -f "$COMPOSE_FILE" pull
  $DC -f "$COMPOSE_FILE" up -d
else
  $DC -f "$COMPOSE_FILE" up -d --build
fi

echo ""
echo "=============================================="
echo " 漫匣 ComicBox 已启动"
echo " 访问地址： http://<服务器IP>:${PORT}"
echo " 访问密码： ${PASSWORD}"
echo " 漫画目录： ${MEDIA_DIR} -> 容器 /comic"
echo " 写真目录： ${PHOTO_DIR} -> 容器 /photo"
echo " 数据目录： ${DATA_DIR}"
if [ ${#EXTRA_MOUNTS[@]} -gt 0 ]; then
  for mount in "${EXTRA_MOUNTS[@]}"; do echo " 额外挂载： ${mount}"; done
fi
echo "=============================================="
echo "提示：首次进入后在「书库管理」添加 /comic 并扫描（漫画），再添加 /photo 并选类型「写真」。"
