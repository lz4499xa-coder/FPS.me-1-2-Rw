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
    def __init__(self, proxy_uri: str = "", tag_name: str = "default"):
        self.proxy_uri = (proxy_uri or "").strip()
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
        insecure_vals = params.get("insecure", []) + params.get("allowInsecure", [])
        insecure = any(v.lower() in ("1", "true") for v in insecure_vals)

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
                raise ValueError("VLESS Reality 节点缺少 pbk 参数")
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
            mport = params.get("mport", [""])[0].strip()
            if mport:
                ports = []
                for seg in mport.split(","):
                    seg = seg.strip()
                    if "-" in seg:
                        ports.append(seg.replace("-", ":"))
                    elif seg.isdigit():
                        ports.append(f"{seg}:{seg}")
                if ports:
                    outbound["server_ports"] = ports
                    outbound.pop("server_port", None)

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
            return {
                "type": "anytls",
                "tag": "proxy",
                "server": u.hostname,
                "server_port": u.port or 443,
                "password": _extract_userinfo(u),
                "tls": self._parse_tls(params, u.hostname, force_enable=True),
            }

        raise ValueError(f"不支持的节点协议: {uri.split('://')[0]}")

    def _build_config(self) -> str:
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
        if not self.proxy_uri:
            raise ValueError(f"[{self.tag_name}] 未配置 proxy_uri，已禁止直连。")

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
                raise RuntimeError(f"sing-box 启动失败:\n{self.get_recent_log()}")
            try:
                with socket.create_connection(("127.0.0.1", self.listen_port), timeout=0.5):
                    print(f"[sing-box:{self.tag_name}] 本地代理已就绪。")
                    return
            except OSError:
                time.sleep(0.5)

        self.stop()
        raise TimeoutError(f"[{self.tag_name}] sing-box 端口监听超时。")

    def restart_same_port(self) -> None:
        """保持同一本地监听端口重启 sing-box，强制重建上游代理握手"""
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self._close_log()
        time.sleep(2)
        self.start()

    def _restart_for_retry(self):
        self.stop()
        time.sleep(3)
        self.listen_port = _get_free_port()
        self.runtime_config_path = f"/tmp/singbox_{self.listen_port}.json"
        self.log_path = f"/tmp/singbox_{self.listen_port}.log"
        self.start()

    def verify_exit_ip(self, max_retries: int = 3) -> dict:
        endpoints = [
            "https://ipinfo.io/json",
            "https://api.ipify.org?format=json",
            "https://ipapi.co/json/",
        ]
        last_err = None

        for attempt in range(1, max_retries + 1):
            proxies = {"http": self.http_proxy_url, "https": self.http_proxy_url}
            for url in endpoints:
                try:
                    resp = requests.get(url, proxies=proxies, timeout=18)
                    resp.raise_for_status()
                    data = resp.json()
                    ip = data.get("ip")
                    if ip:
                        country = data.get("country") or data.get("country_code") or ""
                        tz = data.get("timezone") or ""
                        if not country or not tz:
                            try:
                                info = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=10).json()
                                country = info.get("country") or country
                                tz = info.get("timezone") or tz
                            except Exception:
                                pass
                        return {
                            "ip": ip,
                            "country": country or "Unknown",
                            "timezone": tz,
                        }
                except Exception as e:
                    last_err = e

            if attempt < max_retries:
                print(
                    f"[sing-box:{self.tag_name}] 第 {attempt}/{max_retries} 次出口校验超时，"
                    f"重启 sing-box 重新建立连接..."
                )
                self._restart_for_retry()

        sb_log = self.get_recent_log().strip()
        raise RuntimeError(
            f"[{self.tag_name}] 代理连通性校验失败（已重试 {max_retries} 次）: {last_err}\n"
            f"--- sing-box 日志 ---\n{sb_log or '(无日志输出)'}"
        )

    def _close_log(self):
        if self._log_file and not self._log_file.closed:
            self._log_file.close()

    def get_recent_log(self) -> str:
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
