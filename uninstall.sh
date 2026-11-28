#!/usr/bin/env bash
# 漫匣 ComicBox 卸载脚本
set -euo pipefail

NAME="comicbox"
DATA_DIR=""
DELETE_DATA=0
DELETE_IMAGE=0
YES=0
COMPOSE_FILE="docker-compose.comicbox.yml"

usage() {
  cat <<'EOF'
卸载漫匣 ComicBox

参数：
  -n  容器名称（默认 comicbox）
  -c  数据目录（默认 ./data）
  -d  同时删除数据目录（索引、封面、进度、设置都会丢失）
  -i  同时删除镜像 comicbox:latest
  -y  跳过确认
  -h  显示帮助
EOF
}

while getopts "n:c:diyh" opt; do
  case "$opt" in
    n) NAME="$OPTARG" ;;
    c) DATA_DIR="$OPTARG" ;;
    d) DELETE_DATA=1 ;;
    i) DELETE_IMAGE=1 ;;
    y) YES=1 ;;
    h) usage; exit 0 ;;
    *) usage; exit 1 ;;
  esac
done

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "$DATA_DIR" ]; then DATA_DIR="$ROOT_DIR/data"; fi

if [ "$YES" -ne 1 ]; then
  read -r -p "确认停止并删除容器 ${NAME}？（数据默认保留）[y/N] " reply
  case "$reply" in y|Y|yes|YES) ;; *) echo "已取消"; exit 0 ;; esac
fi

if command -v docker >/dev/null 2>&1; then
  if [ -f "$ROOT_DIR/$COMPOSE_FILE" ]; then
    docker compose -f "$ROOT_DIR/$COMPOSE_FILE" down 2>/dev/null || true
  fi
  docker rm -f "$NAME" 2>/dev/null || true
  if [ "$DELETE_IMAGE" -eq 1 ]; then
    docker rmi comicbox:latest 2>/dev/null || true
  fi
fi

rm -f "$ROOT_DIR/$COMPOSE_FILE" 2>/dev/null || true

if [ "$DELETE_DATA" -eq 1 ]; then
  case "$DATA_DIR" in
    "/"|"") echo "拒绝删除 $DATA_DIR" ;;
    *) rm -rf "$DATA_DIR"; echo "已删除数据目录 $DATA_DIR" ;;
  esac
else
  echo "数据目录已保留：$DATA_DIR"
fi

echo "卸载完成。"
