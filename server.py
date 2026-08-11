# -*- coding: utf-8 -*-
"""
server.py —— AI 用量查询 本地服务
零第三方依赖，仅使用 Python 标准库。

功能：
  - 托管 index.html 前端页面
  - GET  /api/providers            读取配置（密钥脱敏）
  - POST /api/providers            新增 / 更新提供商
  - DELETE /api/providers/<id>     删除提供商
  - GET  /api/adapters             获取所有可选适配器
  - POST /api/query                [可选 body: {"id": "xxx"}] 查询某提供商或全部
  - POST /proxy/{providerId}/...   本地用量代理（拦截并记录请求 token/成本）
  - GET  /api/stats/*              用量统计（summary/trends/providers/models/logs/detail/pricing）
  - POST /api/stats/sync           手动同步会话日志（全局用量）

启动：python server.py   （默认 http://127.0.0.1:8123）
"""

import json
import os
import socket
import sys
import threading
import time
import webbrowser
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import providers  # 适配器注册表
import usage_tracking  # 用量统计/成本
import session_sync  # 会话日志导入（全局用量）
import proxy as usage_proxy  # 本地用量代理

HOST = "127.0.0.1"
PORT = 8123

# ---- 路径：区分"打包资源"与"运行时数据" ----
# 资源目录：打包后为 PyInstaller 解压临时目录（_MEIPASS），存放 index.html 等只读文件
if getattr(sys, "frozen", False):  # PyInstaller 打包运行
    RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
else:  # 源码直接运行
    RESOURCE_DIR = os.path.dirname(os.path.abspath(__file__))
# 数据目录：exe 所在目录，存放 config.json / usage.db（持久化）
DATA_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else RESOURCE_DIR

CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

_lock = threading.Lock()
_session_sync_interval = 60  # 秒
_session_sync_stop = threading.Event()


# ---------------------------------------------------------------------------
# 配置读写（密钥存本机文件 config.json）
# ---------------------------------------------------------------------------
def load_config():
    if not os.path.exists(CONFIG_PATH):
        return []
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_config(cfg_list):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg_list, f, ensure_ascii=False, indent=2)


def mask_key(key):
    if not key:
        return ""
    key = str(key)
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "****" + key[-4:]


def public_provider(p):
    out = dict(p)
    if out.get("api_key"):
        out["api_key"] = mask_key(out["api_key"])
    return out


# ---------------------------------------------------------------------------
# 查询逻辑
# ---------------------------------------------------------------------------
def query_one(provider):
    cls = providers.get_adapter_class(provider.get("type"))
    if not cls:
        return {"id": provider.get("id"), "name": provider.get("name"),
                "ok": False, "error": f"未知适配器类型: {provider.get('type')}"}
    try:
        result = cls().query(provider)
    except Exception as e:
        result = {"ok": False, "error": str(e)}
    result["id"] = provider.get("id")
    result["name"] = provider.get("name")
    result["type"] = provider.get("type")
    return result


def query_many(cfg_list, target_id=None):
    results = []
    for p in cfg_list:
        if target_id and str(p.get("id")) != str(target_id):
            continue
        results.append(query_one(p))
    return results


def _stats_args(qs):
    """从 query string 提取统计过滤参数。返回 (start, end, app_type, provider_id, model)。"""
    def g(k):
        v = qs.get(k)
        return v[0] if v else None
    return g("start"), g("end"), g("app"), g("provider_id"), g("model")


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 静默日志，避免刷屏

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    # ---- GET ----
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            self._serve_file("index.html", "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self._send(404, "not found")
        elif path == "/api/providers":
            with _lock:
                cfg = load_config()
            self._send(200, [public_provider(p) for p in cfg])
        elif path == "/api/adapters":
            self._send(200, providers.all_adapters())
        elif path == "/api/stats/summary":
            self._send(200, usage_tracking.get_usage_summary(*_stats_args(qs)))
        elif path == "/api/stats/trends":
            self._send(200, usage_tracking.get_daily_trends(*_stats_args(qs)))
        elif path == "/api/stats/providers":
            self._send(200, usage_tracking.get_provider_stats(*_stats_args(qs)[:3]))
        elif path == "/api/stats/models":
            self._send(200, usage_tracking.get_model_stats(*_stats_args(qs)[:3]))
        elif path == "/api/stats/logs":
            try:
                page = max(int(qs.get("page", ["0"])[0]), 0)
                size = min(max(int(qs.get("page_size", ["20"])[0]), 1), 100)
            except (ValueError, TypeError):
                page, size = 0, 20
            status = qs.get("status", [None])[0]
            if status is not None:
                try:
                    status = int(status)
                except (ValueError, TypeError):
                    status = None
            self._send(200, usage_tracking.get_request_logs(
                *_stats_args(qs)[:4], status=status, page=page, page_size=size))
        elif path.startswith("/api/stats/logs/"):
            rid = path.rsplit("/", 1)[-1]
            self._send(200, usage_tracking.get_request_detail(urllib.parse.unquote(rid)) or {"error": "not found"})
        elif path == "/api/stats/pricing":
            self._send(200, usage_tracking.list_pricing())
        elif path.startswith("/api/"):
            self._send(404, {"error": "not found"})
        else:
            self._serve_static(path)

    def _serve_static(self, path):
        """服务静态文件（index.html / js / css 等），防路径穿越。"""
        # 去掉开头的 /，规范化
        rel = path.lstrip("/")
        if rel in (".", ""):
            rel = "index.html"
        fp = os.path.realpath(os.path.join(RESOURCE_DIR, rel))
        if not fp.startswith(os.path.realpath(RESOURCE_DIR) + os.sep) or not os.path.isfile(fp):
            self._send(404, {"error": "not found"})
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(fp)[1].lower(), "application/octet-stream")
        self._serve_file_bytes(fp, ctype)

    def _serve_file(self, name, ctype):
        fp = os.path.join(RESOURCE_DIR, name)
        if not os.path.exists(fp):
            self._send(404, {"error": f"{name} not found"})
            return
        self._serve_file_bytes(fp, ctype)

    def _serve_file_bytes(self, fp, ctype):
        with open(fp, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---- POST ----
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        # 用量代理：/proxy/{providerId}/v1/... （body 原样透传，不解析 JSON）
        if path.startswith("/proxy/"):
            self._handle_proxy_request(path)
            return

        data = self._read_json_body()

        if path == "/api/providers":
            with _lock:
                cfg = load_config()
                if data.get("id"):
                    for i, p in enumerate(cfg):
                        if str(p.get("id")) == str(data["id"]):
                            merged = dict(p)
                            merged.update(data)
                            cfg[i] = merged
                            break
                    else:
                        data["id"] = _new_id(cfg)
                        cfg.append(data)
                else:
                    data["id"] = _new_id(cfg)
                    cfg.append(data)
                save_config(cfg)
            self._send(200, public_provider(data))
        elif path == "/api/query":
            with _lock:
                cfg = load_config()
            results = query_many(cfg, data.get("id"))
            self._send(200, results)
        elif path == "/api/stats/pricing":
            mid = data.get("model_id")
            if not mid:
                self._send(400, {"error": "model_id required"})
                return
            usage_tracking.upsert_pricing(
                mid, data.get("display_name") or mid,
                data.get("input") or 0, data.get("output") or 0,
                data.get("cache_read") or 0, data.get("cache_write") or 0)
            self._send(200, {"ok": True})
        elif path == "/api/stats/pricing/delete":
            mid = data.get("model_id")
            if not mid:
                self._send(400, {"error": "model_id required"})
                return
            usage_tracking.delete_pricing(mid)
            self._send(200, {"ok": True})
        elif path == "/api/stats/sync":
            result = session_sync.sync_all(
                projects_dir=data.get("projects_dir"),
                codex_dir=data.get("codex_dir"),
                gemini_dir=data.get("gemini_dir"),
                opencode_db=data.get("opencode_db"))
            self._send(200, result)
        elif path == "/api/stats/rebuild_codex":
            result = session_sync.rebuild_codex_usage()
            self._send(200, result)
        else:
            self._send(404, {"error": "not found"})

    def _handle_proxy_request(self, path):
        """处理 /proxy/{providerId}/... 的用量代理请求。"""
        parts = [s for s in path.split("/") if s]
        if len(parts) < 3 or parts[0] != "proxy":
            self._send(404, {"error": "bad proxy path"})
            return
        provider_id = parts[1]
        proxy_path = "/" + "/".join(parts[2:])  # 上游路径

        with _lock:
            cfg = load_config()
        provider = next((p for p in cfg if str(p.get("id")) == provider_id), None)
        if not provider:
            self._send(404, {"error": f"provider {provider_id} not found"})
            return

        base_url = (provider.get("base_url") or "").rstrip("/")
        if not base_url:
            self._send(400, {"error": "provider base_url not set"})
            return

        # 读取请求体
        length = int(self.headers.get("Content-Length") or 0)
        body_bytes = self.rfile.read(length) if length else b""

        # 客户端可能带自己的 key，或回落到 provider 的 key
        auth = self.headers.get("Authorization") or ""
        api_key = None
        if auth.lower().startswith("bearer "):
            incoming_key = auth[7:].strip()
            if incoming_key:
                api_key = incoming_key
        if not api_key:
            api_key = provider.get("api_key")

        # app_type：可选，从请求头 X-App-Type 或 provider type 推断
        app_type = self.headers.get("X-App-Type") or provider.get("app_type") or \
            provider.get("type") or "claude"

        # 转发头
        headers = {k: v for k, v in self.headers.items()}

        status, resp_bytes, is_streaming = usage_proxy.handle_proxy_request(
            self.command, proxy_path, headers, body_bytes,
            base_url=base_url, provider_id=provider_id,
            provider_type=provider.get("type"), app_type=app_type,
            api_key=api_key,
        )
        self.send_response(status)
        ctype = "text/event-stream" if is_streaming else "application/json"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(resp_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(resp_bytes)

    # ---- DELETE ----
    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        parts = [s for s in parsed.path.split("/") if s]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "providers":
            pid = parts[2]
            with _lock:
                cfg = load_config()
                cfg = [p for p in cfg if str(p.get("id")) != str(pid)]
                save_config(cfg)
            self._send(200, {"ok": True})
        else:
            self._send(404, {"error": "not found"})


def _new_id(cfg):
    used = {str(p.get("id")) for p in cfg}
    n = 1
    while str(n) in used:
        n += 1
    return str(n)


def _session_sync_loop():
    """后台定期同步会话日志（全局用量）。"""
    while not _session_sync_stop.wait(_session_sync_interval):
        try:
            session_sync.sync_all()
        except Exception:
            pass


def _is_already_running():
    """检测本服务是否已在运行（尝试连接目标端口）。返回 True 表示已运行。"""
    try:
        s = socket.create_connection((HOST, PORT), timeout=1)
        s.close()
        return True
    except OSError:
        return False


def _open_browser():
    """后台线程打开默认浏览器（延迟等端口就绪）。"""
    time.sleep(0.5)
    try:
        webbrowser.open(f"http://{HOST}:{PORT}")
    except Exception:
        pass


def main():
    # 防重复启动：端口已被占用说明已有实例在运行，打开浏览器后退出
    if _is_already_running():
        print(f"[警告] 服务已在运行: http://{HOST}:{PORT}，本次启动已取消。")
        print("如需重启，请先停止现有实例再运行。")
        # 服务已在运行、端口必然就绪，直接同步打开浏览器再退出
        # （不能放守护线程：sys.exit 会立即终止进程，线程来不及执行）
        if os.environ.get("AI_USAGE_NO_BROWSER") != "1":
            try:
                webbrowser.open(f"http://{HOST}:{PORT}")
            except Exception:
                pass
        sys.exit(0)

    usage_tracking.init_all()
    session_sync._init_sync_table()
    no_sync = os.environ.get("AI_USAGE_NO_SYNC") == "1"
    if not no_sync:
        # 启动后台会话日志同步线程
        threading.Thread(target=_session_sync_loop, daemon=True).start()
        try:
            session_sync.sync_all()
        except Exception:
            pass

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"AI 用量查询 已启动: http://{HOST}:{PORT}")
    print(f"  用量代理入口: http://{HOST}:{PORT}/proxy/<providerId>/...")
    print("按 Ctrl+C 停止。")

    # 启动后自动用默认浏览器打开（可用环境变量 AI_USAGE_NO_BROWSER=1 关闭）
    if os.environ.get("AI_USAGE_NO_BROWSER") != "1":
        threading.Thread(target=_open_browser, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
