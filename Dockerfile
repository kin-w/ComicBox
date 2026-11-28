# Xray 核心从官方 Release 获取，固定版本并校验 SHA-256（不使用本地 bin/xray）
FROM alpine:3.22 AS xray

ARG XRAY_VERSION=26.11.9
ARG XRAY_SHA256=b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82

RUN apk add --no-cache curl unzip ca-certificates \
    && curl -fsSL --retry 3 -o /tmp/xray.zip \
       "https://github.com/XTLS/Xray-core/releases/download/v${XRAY_VERSION}/Xray-linux-64.zip" \
    && echo "${XRAY_SHA256}  /tmp/xray.zip" | sha256sum -c - \
    && unzip -q /tmp/xray.zip -d /xray \
    && chmod +x /xray/xray


FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    COMIC_DATA=/data \
    COMIC_PORT=7788 \
    COMIC_HOST=0.0.0.0 \
    COMIC_ROOTS=/comic:/photo

# libarchive-tools 提供 bsdtar，用于读取 CBR/RAR（含 RAR5），无需额外环境依赖
RUN apt-get update \
    && apt-get install -y --no-install-recommends libarchive-tools tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# VMESS 代理依赖 Xray 核心；放入镜像 PATH（/usr/local/bin/xray）即可启用
COPY --from=xray /xray/xray /usr/local/bin/xray
RUN chmod +x /usr/local/bin/xray

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
COPY rules ./rules
COPY language ./language

RUN mkdir -p /data /comic /photo

VOLUME ["/data"]
EXPOSE 7788

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7788/healthz', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7788", "--proxy-headers"]
