#!/usr/bin/env bash
# 漫匣 ComicBox 部署脚本：自动创建 docker-compose 中所有宿主机绑定目录后启动
# 用法： bash deploy.sh [-f compose文件] [docker compose 参数...]
# 例：  bash deploy.sh                 # 使用当前目录 docker-compose.yml
#       bash deploy.sh -f docker-compose.comicbox.yml
#       bash deploy.sh --build         # 透传给 docker compose up
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}"
COMPOSE_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    -f|--file)
      [ $# -ge 2 ] || { echo "缺少 -f 的文件名" >&2; exit 1; }
      COMPOSE_FILE="$2"; shift 2 ;;
    -h|--help)
      cat <<'EOF'
用法： bash deploy.sh [-f compose文件] [docker compose 参数...]

  -f, --file   指定 Compose 文件（默认 docker-compose.yml）
  其余参数原样传给 docker compose up，例如 --build、--force-recreate

脚本会先读取 Compose 文件中所有绑定挂载（形如 ./xxx:/xxx 或 /abs/xxx:/xxx），
自动创建不存在的宿主机目录，再执行 docker compose up -d。
EOF
      exit 0 ;;
    *)
      COMPOSE_ARGS+=("$1"); shift ;;
  esac
done

if [ ! -f "$COMPOSE_FILE" ]; then
  echo "未找到 Compose 文件：$COMPOSE_FILE" >&2
  exit 1
fi

# 提取 volumes 中的宿主机绑定路径（跳过命名卷与只写容器路径，如 data:/data）
HOST_PATHS="$(
  awk '
    function trim(s) { sub(/^[[:space:]]+/, "", s); sub(/[[:space:]]+$/, "", s); return s }
    /^[[:space:]]*volumes:[[:space:]]*$/ { invol = 1; next }
    invol && /^[[:space:]]*#/ { next }
    invol && /^[[:space:]]*$/ { next }
    invol && /^[[:space:]]*-[[:space:]]*/ {
      line = trim($0)
      sub(/^-[[:space:]]*/, "", line)
      n = split(line, parts, ":")
      if (n >= 2) {
        host = parts[1]
        if (host ~ /^\./ || host ~ /^\//) print host
      }
      next
    }
    invol && !/^[[:space:]]*-/ { invol = 0 }
  ' "$COMPOSE_FILE"
)"

if [ -n "$HOST_PATHS" ]; then
  while IFS= read -r path; do
    [ -z "$path" ] && continue
    path="${path%\"}"; path="${path#\"}"
    path="$(printf '%s' "$path" | tr -d "\"'")"
    case "$path" in
      *'$'*)
        echo "跳过含变量的挂载路径：$path（请先确保变量指向的目录存在）" >&2
        continue ;;
      "~/"*) path="${HOME}/${path#\~/}" ;;
      "~") path="$HOME" ;;
    esac
    if [ ! -d "$path" ]; then
      mkdir -p "$path"
      echo "已创建挂载目录：$path"
    fi
  done <<< "$HOST_PATHS"
fi

if docker compose version >/dev/null 2>&1; then
  DC=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  DC=(docker-compose)
else
  echo "未找到 docker compose，请先安装 Docker Compose 插件" >&2
  exit 1
fi

if [ ${#COMPOSE_ARGS[@]} -gt 0 ]; then
  "${DC[@]}" -f "$COMPOSE_FILE" up -d "${COMPOSE_ARGS[@]}"
else
  "${DC[@]}" -f "$COMPOSE_FILE" up -d
fi
