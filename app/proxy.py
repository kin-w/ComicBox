"""网络代理：统一解析 HTTP/HTTPS/SOCKS5/VMESS 代理配置，产出可复用的 urllib opener。

- HTTP / HTTPS / SOCKS5：直接生成带代理的 opener（HTTP/HTTPS 用内置 ProxyHandler，
  SOCKS5 用 PySocks 的 SocksiPyHandler）。
- VMESS：通过系统 PATH 中的 xray/v2ray 二进制启动一个本地 SOCKS5 端口，
  再走 SOCKS5 转发。若未安装二进制则报错并给出提示。

代理配置结构（JSON 可序列化）：
    {
        "enabled": true,
        "protocol": "http" | "https" | "socks5" | "vmess",
        "host": "127.0.0.1",
        "port": 1080,
        "username": "",
        "password": "",
        "link": "vmess://..."      # 仅 vmess 使用
    }
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

PROTOCOLS = ("http", "https", "socks5", "vmess")

_VMESS_PROCESSES: dict[str, tuple[subprocess.Popen, int, str]] = {}
_VMESS_LOCK = threading.Lock()


@dataclass
class ProxyConfig:
    enabled: bool = False
    protocol: str = "http"
    host: str = ""
    port: int = 0
    username: str = ""
    password: str = ""
    link: str = ""  # vmess:// 链接（仅 vmess 协议）

    @staticmethod
    def from_dict(data: Optional[dict]) -> "ProxyConfig":
        if not isinstance(data, dict):
            return ProxyConfig()
        proto = str(data.get("protocol") or "http").lower()
        if proto not in PROTOCOLS:
            proto = "http"
        try:
            port = int(data.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        return ProxyConfig(
            enabled=bool(data.get("enabled")),
            protocol=proto,
            host=str(data.get("host") or "").strip(),
            port=port,
            username=str(data.get("username") or "").strip(),
            password=str(data.get("password") or "").strip(),
            link=str(data.get("link") or "").strip(),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "protocol": self.protocol,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "password": self.password,
            "link": self.link,
        }

    def valid(self) -> bool:
        """是否具备可用的配置（忽略 enabled 开关）。"""
        if self.protocol == "vmess":
            return bool(self.link and self.link.startswith(("vmess://", "vless://")))
        return bool(self.host and self.port)


def _socks_handler(host: str, port: int, username: str = "", password: str = "") -> object:
    """构建 SOCKS5 处理器（可选账号密码）。"""
    try:
        import socks  # PySocks
        from sockshandler import SocksiPyHandler  # PySocks 自带的 urllib 适配器
    except ImportError as exc:  # pragma: no cover
        raise ProxyError("未安装 PySocks 依赖，无法使用 SOCKS5 代理") from exc
    # 本地解析域名（rdns=False）：多数代理节点的远端 DNS 会被 GFW 污染，
    # 把域名发给代理解析反而连到错误 IP 导致 TLS EOF；本地解析再经隧道转发更可靠。
    rdns = False
    if username:
        return SocksiPyHandler(
            socks.SOCKS5, host, port, username=username, password=password, rdns=rdns
        )
    return SocksiPyHandler(socks.SOCKS5, host, port, rdns=rdns)


def _http_proxy_url(protocol: str, host: str, port: int, username: str, password: str) -> str:
    scheme = "https" if protocol == "https" else "http"
    auth = ""
    if username:
        from urllib.parse import quote

        auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
    return f"{scheme}://{auth}{host}:{port}"


class ProxyError(Exception):
    pass


def _find_v2ray_bin() -> Optional[str]:
    for name in ("xray", "v2ray"):
        path = shutil.which(name)
        if path:
            return path
    # 常见安装位置兜底
    for cand in (
        "/usr/local/bin/xray",
        "/usr/bin/xray",
        "/usr/local/bin/v2ray",
        "/usr/bin/v2ray",
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _decode_vmess(link: str) -> dict:
    """解析 vmess:// 链接为 xray 出站配置（保留核心字段）。

    支持两种常见格式：
    1. JSON 格式：vmess://base64({"add":..., "port":..., "id":..., "aid":..., "net":..., ...})
    2. 老式 compact 格式：vmess://base64(security:uuid@host:port)?remarks=...&alterId=...
    """
    if link.startswith("vless://"):
        raise ProxyError("暂不支持 vless:// 链接，请使用 vmess://")

    payload = link[len("vmess://"):]
    query = ""
    if "?" in payload:
        payload, query = payload.split("?", 1)

    try:
        raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    except Exception as exc:
        raise ProxyError("vmess 链接 base64 解析失败：" + str(exc)) from exc

    # 1. JSON 格式
    try:
        cfg = json.loads(raw.decode("utf-8"))
        if isinstance(cfg, dict):
            if not cfg.get("add") or not cfg.get("port"):
                raise ProxyError("vmess 链接缺少服务器地址或端口")
            return cfg
    except (ValueError, UnicodeDecodeError):
        pass

    # 2. 老式 compact 格式：security:uuid@host:port
    text = raw.decode("utf-8", "ignore").strip()
    m = re.match(r"^(?:(?P<security>[^:@]+):)?(?P<id>[0-9a-fA-F-]{36})@(?P<add>[^:]+):(?P<port>\d+)$", text)
    if not m:
        raise ProxyError("无法识别的 vmess 链接格式：" + text[:60])

    # 从查询参数补充 alterId / remarks
    qparams = {}
    if query:
        for pair in query.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                qparams[urllib.parse.unquote(k)] = urllib.parse.unquote(v)

    return {
        "add": m.group("add"),
        "port": int(m.group("port")),
        "id": m.group("id"),
        "aid": int(qparams.get("alterId") or 0),
        "net": "tcp",
        "scy": m.group("security") or "auto",
        "remarks": qparams.get("remarks") or "",
    }


def _start_vmess(link: str) -> tuple[str, int]:
    """启动一个 xray 本地 SOCKS5 出站，返回 (host, port)。结果按链接缓存复用。"""
    with _VMESS_LOCK:
        key = link
        if key in _VMESS_PROCESSES:
            proc, port, _ = _VMESS_PROCESSES[key]
            if proc.poll() is None:
                return "127.0.0.1", port
            del _VMESS_PROCESSES[key]

        bin_path = _find_v2ray_bin()
        if not bin_path:
            raise ProxyError(
                "未检测到 xray/v2ray 二进制。VMESS 代理需要先安装 Xray 核心"
                "（如 apt install xray 或手动放置 xray 到 PATH）。"
            )

        cfg = _decode_vmess(link)
        host = str(cfg["add"])
        port = int(cfg["port"])
        user_id = str(cfg.get("id") or "")
        aid = int(cfg.get("aid") or cfg.get("alterId") or 0)
        net = str(cfg.get("net") or "tcp")
        security = str(cfg.get("scy") or cfg.get("security") or "auto")
        path = str(cfg.get("path") or "")
        tls = str(cfg.get("tls") or "").lower() in ("1", "tls", "true")
        sni = str(cfg.get("sni") or cfg.get("host") or "")

        local_port = _free_port()
        xray_cfg = {
            "log": {"loglevel": "none"},
            "inbounds": [{
                "listen": "127.0.0.1",
                "port": local_port,
                "protocol": "socks",
                "settings": {"udp": False},
            }],
            "outbounds": [{
                "protocol": "vmess",
                "settings": {
                    "vnext": [{
                        "address": host,
                        "port": port,
                        "users": [{"id": user_id, "alterId": aid, "security": security}],
                    }]
                },
                "streamSettings": {},
            }],
        }
        ss = xray_cfg["outbounds"][0]["streamSettings"]
        if net != "tcp":
            ss["network"] = net
        if path:
            ss.setdefault("wsSettings", {})["path"] = path
        if tls:
            ss["security"] = "tls"
            if sni:
                ss["tlsSettings"] = {"serverName": sni}

        tmp_cfg = os.path.join(
            os.environ.get("TMPDIR", "/tmp"), f"mb_vmess_{local_port}.json"
        )
        try:
            with open(tmp_cfg, "w", encoding="utf-8") as fh:
                json.dump(xray_cfg, fh, ensure_ascii=False)
        except OSError as exc:
            raise ProxyError("无法写入 vmess 临时配置：" + str(exc)) from exc

        try:
            proc = subprocess.Popen(
                [bin_path, "run", "-c", tmp_cfg],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ProxyError("无法启动 xray/v2ray：" + str(exc)) from exc

        _VMESS_PROCESSES[key] = (proc, local_port, tmp_cfg)
        return "127.0.0.1", local_port


def proxy_handlers(proxy: Optional[ProxyConfig] = None) -> list:
    """返回代理对应的 urllib handler 列表；proxy 为空或未启用时返回空列表。

    调用方（network.py）负责与 Cookie 处理器组合成完整 opener。
    """
    if not proxy or not proxy.enabled:
        return []
    if not proxy.valid():
        raise ProxyError("代理配置不完整：缺少地址/端口或 vmess 链接")
    if proxy.protocol in ("http", "https"):
        url = _http_proxy_url(proxy.protocol, proxy.host, proxy.port, proxy.username, proxy.password)
        return [urllib.request.ProxyHandler({"http": url, "https": url})]
    if proxy.protocol == "socks5":
        return [_socks_handler(proxy.host, proxy.port, proxy.username, proxy.password)]
    if proxy.protocol == "vmess":
        host, port = _start_vmess(proxy.link)
        return [_socks_handler(host, port)]
    raise ProxyError(f"不支持的代理协议：{proxy.protocol}")


def proxy_urls_for_cffi(proxy: Optional["ProxyConfig"] = None) -> dict:
    """把代理配置转成 curl_cffi 可用的 proxies 字典（{"http": url, "https": url}）。

    - http/https：直接转成 http://user:pass@host:port
    - socks5：转成 socks5://user:pass@host:port
    - vmess：先启动本地 xray socks5 端口，再转成 socks5://127.0.0.1:port
    未启用/无配置时返回空字典（直连）。
    """
    if not proxy or not proxy.enabled:
        return {}
    if not proxy.valid():
        raise ProxyError("代理配置不完整：缺少地址/端口或 vmess 链接")
    if proxy.protocol in ("http", "https"):
        url = _http_proxy_url(proxy.protocol, proxy.host, proxy.port, proxy.username, proxy.password)
        return {"http": url, "https": url}
    if proxy.protocol == "socks5":
        auth = ""
        if proxy.username:
            from urllib.parse import quote

            auth = f"{quote(proxy.username, safe='')}:{quote(proxy.password, safe='')}@"
        url = f"socks5://{auth}{proxy.host}:{proxy.port}"
        return {"http": url, "https": url}
    if proxy.protocol == "vmess":
        host, port = _start_vmess(proxy.link)
        url = f"socks5://{host}:{port}"
        return {"http": url, "https": url}
    raise ProxyError(f"不支持的代理协议：{proxy.protocol}")


def test_proxy(proxy: "ProxyConfig", target: str = "https://www.google.com/generate_204") -> dict:
    """测试代理连通性并测量延迟。

    proxy：待测代理配置（测速独立于 enabled 开关，只要 valid 即测）。
    target：探测目标 URL，默认用 Google 的 204 端点（无响应体，最快）。
    返回 {ok, ms, ip, error}。失败时 ok=False 并给出原因。
    """
    if not proxy.valid():
        return {"ok": False, "ms": 0, "ip": "", "error": "代理配置不完整：缺少地址/端口或 vmess 链接"}

    # 用真实 enabled 开关构建 handler（proxy_handlers 要求 enabled 才生效）
    probe = ProxyConfig(
        enabled=True,
        protocol=proxy.protocol,
        host=proxy.host,
        port=proxy.port,
        username=proxy.username,
        password=proxy.password,
        link=proxy.link,
    )
    try:
        handlers = proxy_handlers(probe)
    except ProxyError as exc:
        return {"ok": False, "ms": 0, "ip": "", "error": str(exc)}

    start = time.time()
    try:
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(target, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        })
        with opener.open(req, timeout=12) as resp:
            # 读取少量内容以确认数据通路正常（204 则直接跳过）
            if resp.status != 204:
                resp.read(1)
            status = resp.status
    except Exception as exc:  # noqa: BLE001 - 返回给前端展示
        return {"ok": False, "ms": int((time.time() - start) * 1000), "ip": "", "error": str(exc)[:200]}
    return {
        "ok": 200 <= status < 400,
        "ms": int((time.time() - start) * 1000),
        "ip": "",
        "error": "" if 200 <= status < 400 else f"HTTP {status}",
    }


def shutdown() -> None:
    """停止所有 vmess 子进程。"""
    with _VMESS_LOCK:
        for key, (proc, _, cfg_path) in list(_VMESS_PROCESSES.items()):
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                os.remove(cfg_path)
            except OSError:
                pass
        _VMESS_PROCESSES.clear()
