import base64
import json
import os
import socket
import subprocess
import time
from urllib.parse import parse_qs, unquote, urlparse

import requests


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _extract_userinfo(parsed) -> str:
    """完整提取 userinfo，防止密码中包含冒号(:)时被 urlparse 截断"""
    if parsed.username is None:
        return ""
    if parsed.password is not None:
        return f"{unquote(parsed.username)}:{unquote(parsed.password)}"
    return unquote(parsed.username)


class SingBoxManager:
    def __init__(self, proxy_uri: str = "", custom_config_path: str = "", tag_name: str = "default"):
        self.proxy_uri = (proxy_uri or "").strip()
        self.custom_config_path = (custom_config_path or "").strip()
        self.tag_name = tag_name
        self.listen_port = _get_free_port()
        self.runtime_config_path = f"/tmp/singbox_{self.listen_port}.json"
        self.log_path = f"/tmp/singbox_{self.listen_port}.log"
        self.process = None
        self._log_file = None

    @property
    def http_proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.listen_port}"

    @property
    def socks5_proxy_url(self) -> str:
        return f"socks5://127.0.0.1:{self.listen_port}"

    def _parse_tls(self, params: dict, default_sni: str, force_enable: bool = False) -> dict:
        security = params.get("security", [""])[0].lower()
        tls_param = params.get("tls", [""])[0].lower()
        tls_enabled = force_enable or security in ("tls", "reality") or tls_param in ("1", "true", "tls")
        if not tls_enabled:
            return {}

        sni = params.get("sni", [default_sni])[0] or default_sni
        insecure = params.get("insecure", params.get("allowInsecure", ["0"]))[0].lower() in ("1", "true")

        tls_cfg = {
            "enabled": True,
            "server_name": sni,
            "insecure": insecure,
        }

        alpn_raw = params.get("alpn", [""])[0]
        if alpn_raw:
            tls_cfg["alpn"] = [x.strip() for x in alpn_raw.split(",") if x.strip()]

        fp = params.get("fp", [""])[0]
        if fp:
            tls_cfg["utls"] = {"enabled": True, "fingerprint": fp}

        if security == "reality":
            pbk = params.get("pbk", [""])[0]
            if not pbk:
                raise ValueError("VLESS Reality 节点缺少 pbk (public_key) 参数")
            tls_cfg["reality"] = {
                "enabled": True,
                "public_key": pbk,
                "short_id": params.get("sid", [""])[0],
            }
            if "utls" not in tls_cfg:
                tls_cfg["utls"] = {"enabled": True, "fingerprint": "chrome"}

        return tls_cfg

    def _parse_transport(self, params: dict) -> dict:
        net_type = params.get("type", params.get("net", ["tcp"]))[0].lower()
        if net_type == "ws":
            transport = {"type": "ws", "path": params.get("path", ["/"])[0] or "/"}
            host = params.get("host", [""])[0]
            if host:
                transport["headers"] = {"Host": host}
            return transport
        if net_type == "grpc":
            return {"type": "grpc", "service_name": params.get("serviceName", [""])[0]}
        if net_type == "httpupgrade":
            transport = {"type": "httpupgrade", "path": params.get("path", ["/"])[0] or "/"}
            host = params.get("host", [""])[0]
            if host:
                transport["host"] = host
            return transport
        return {}

    def _parse_uri_to_outbound(self, uri: str) -> dict:
        if uri.startswith("vless://"):
            u = urlparse(uri)
            params = parse_qs(u.query)
            if not u.hostname:
                raise ValueError("VLESS 链接缺少服务器地址")
            outbound = {
                "type": "vless",
                "tag": "proxy",
                "server": u.hostname,
                "server_port": u.port or 443,
                "uuid": _extract_userinfo(u),
            }
            flow = params.get("flow", [""])[0]
            if flow:
                outbound["flow"] = flow
            tls = self._parse_tls(params, u.hostname)
            if tls:
                outbound["tls"] = tls
            transport = self._parse_transport(params)
            if transport:
                outbound["transport"] = transport
            return outbound

        if uri.startswith("vmess://"):
            raw = uri[8:].strip()
            padding = "=" * (-len(raw) % 4)
            try:
                decoded = base64.b64decode(raw + padding).decode("utf-8")
            except Exception:
                decoded = base64.urlsafe_b64decode(raw + padding).decode("utf-8")
            data = json.loads(decoded)
            outbound = {
                "type": "vmess",
                "tag": "proxy",
                "server": data["add"],
                "server_port": int(data["port"]),
                "uuid": data["id"],
                "security": data.get("scy", "auto") or "auto",
                "alter_id": int(data.get("aid", 0) or 0),
            }
            if str(data.get("tls", "")).lower() in ("tls", "1", "true"):
                tls_cfg = {
                    "enabled": True,
                    "server_name": data.get("sni") or data.get("host") or data["add"],
                    "insecure": str(data.get("insecure", "0")).lower() in ("1", "true"),
                }
                if data.get("fp"):
                    tls_cfg["utls"] = {"enabled": True, "fingerprint": data["fp"]}
                outbound["tls"] = tls_cfg

            net = str(data.get("net", "tcp")).lower()
            if net == "ws":
                ws = {"type": "ws", "path": data.get("path") or "/"}
                host = data.get("host")
                if host:
                    ws["headers"] = {"Host": host}
                outbound["transport"] = ws
            elif net == "grpc":
                outbound["transport"] = {"type": "grpc", "service_name": data.get("path", "")}
            return outbound

        if uri.startswith(("hy2://", "hysteria2://")):
            u = urlparse(uri)
            params = parse_qs(u.query)
            if not u.hostname:
                raise ValueError("Hysteria2 链接缺少服务器地址")
            outbound = {
                "type": "hysteria2",
                "tag": "proxy",
                "server": u.hostname,
                "server_port": u.port or 443,
                "password": _extract_userinfo(u),
                "tls": self._parse_tls(params, u.hostname, force_enable=True),
            }
            obfs = params.get("obfs", [""])[0].lower()
            if obfs and obfs != "none":
                outbound["obfs"] = {
                    "type": obfs,
                    "password": params.get("obfs-password", [""])[0],
                }
            return outbound

        if uri.startswith("anytls://"):
            u = urlparse(uri)
            params = parse_qs(u.query)
            if not u.hostname:
                raise ValueError("AnyTLS 链接缺少服务器地址")
            outbound = {
                "type": "anytls",
                "tag": "proxy",
                "server": u.hostname,
                "server_port": u.port or 443,
                "password": _extract_userinfo(u),
                "tls": self._parse_tls(params, u.hostname, force_enable=True),
            }
            return outbound

        raise ValueError(f"不支持的节点协议: {uri.split('://')[0]}")

    def _build_config(self) -> str:
        if self.custom_config_path:
            if not os.path.exists(self.custom_config_path):
                raise FileNotFoundError(f"自定义 sing-box 配置文件不存在: {self.custom_config_path}")
            # 读取自定义配置并覆写本地监听端口，避免多账号端口冲突
            with open(self.custom_config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if "inbounds" in cfg and cfg["inbounds"]:
                cfg["inbounds"][0]["listen"] = "127.0.0.1"
                cfg["inbounds"][0]["listen_port"] = self.listen_port
            with open(self.runtime_config_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
            return self.runtime_config_path

        outbound = self._parse_uri_to_outbound(self.proxy_uri)
        config = {
            "log": {"level": "warn", "timestamp": True},
            "inbounds": [
                {
                    "type": "mixed",
                    "tag": "mixed-in",
                    "listen": "127.0.0.1",
                    "listen_port": self.listen_port,
                }
            ],
            "outbounds": [
                outbound,
                {"type": "direct", "tag": "direct"},
            ],
            "route": {"final": "proxy"},
        }
        with open(self.runtime_config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        return self.runtime_config_path

    def start(self) -> None:
        if not self.proxy_uri and not self.custom_config_path:
            raise ValueError(f"[{self.tag_name}] 未配置出口节点。多账号风控模式下禁止直连，请配置 proxy_uri 或 singbox_config。")

        cfg_path = self._build_config()
        self._log_file = open(self.log_path, "w", encoding="utf-8")
        print(f"[sing-box:{self.tag_name}] 启动本地代理 127.0.0.1:{self.listen_port} ...")

        self.process = subprocess.Popen(
            ["sing-box", "run", "-c", cfg_path],
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )

        for _ in range(24):
            if self.process.poll() is not None:
                self._close_log()
                err = self._read_log()
                raise RuntimeError(f"sing-box 启动失败:\n{err}")
            try:
                with socket.create_connection(("127.0.0.1", self.listen_port), timeout=0.5):
                    print(f"[sing-box:{self.tag_name}] 本地端口已就绪。")
                    return
            except OSError:
                time.sleep(0.5)

        self.stop()
        raise TimeoutError(f"[{self.tag_name}] sing-box 监听超时。")

    def verify_exit_ip(self) -> dict:
        """通过本地代理校验真实出口 IP 与时区，防止假连或 IP 碰撞"""
        proxies = {"http": self.http_proxy_url, "https": self.http_proxy_url}
        endpoints = [
            "https://ipinfo.io/json",
            "https://ipapi.co/json/",
            "https://api.ipify.org?format=json",
        ]
        last_err = None
        for url in endpoints:
            try:
                resp = requests.get(url, proxies=proxies, timeout=15)
                resp.raise_for_status()
                data = resp.json()
                ip = data.get("ip")
                if ip:
                    return {
                        "ip": ip,
                        "country": data.get("country") or data.get("country_code") or "Unknown",
                        "timezone": data.get("timezone") or "",
                    }
            except Exception as e:
                last_err = e
        raise RuntimeError(f"[{self.tag_name}] 代理连通性校验失败，无法获取出口 IP: {last_err}")

    def _close_log(self):
        if self._log_file and not self._log_file.closed:
            self._log_file.close()

    def _read_log(self) -> str:
        if os.path.exists(self.log_path):
            with open(self.log_path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()[-1500:]
        return ""

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self._close_log()
        for path in (self.runtime_config_path, self.log_path):
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
