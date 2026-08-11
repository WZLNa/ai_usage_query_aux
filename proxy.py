# -*- coding: utf-8 -*-
"""
proxy.py —— 本地用量代理（复刻 cc-switch 的代理记账层）

用户在 AI 工具（Claude Code / Codex / OpenCode 等）里把 base_url 指向
  http://127.0.0.1:8123/proxy/{providerId}
工具发来的请求会在此拦截：解析上游响应的 usage -> 算成本 -> 写入 SQLite，
然后把真实上游的响应原样转发给工具。

支持协议：
  - OpenAI Chat      /v1/chat/completions
  - OpenAI Responses /v1/responses
  - Anthropic        /v1/messages
  - Gemini           /v1beta/models/{model}:generateContent (简化路径匹配)

关键设计：
  - token 全部来自上游响应 usage 字段（流式走 SSE 事件聚合）
  - 模型归因优先级: usage.model -> body.model -> 上游回显 -> 请求模型
  - 使用 urllib 转发，兼容流式（逐块透传）
"""

import io
import json
import time
import datetime
import urllib.request
import urllib.error
import urllib.parse

from usage_tracking import (
    parse_openai_response, parse_openai_stream_events,
    parse_anthropic_response, parse_anthropic_stream_events,
    parse_gemini_response, parse_gemini_stream_events,
    log_request,
)


def _detect_protocol(path):
    """根据路径判定协议。返回 (protocol, upstream_suffix) 或 None。"""
    p = path.rstrip("/")
    # 形如 /v1/chat/completions, /v1/messages, /v1/responses, /v1beta/...
    if p.endswith("/chat/completions"):
        return "openai", p[p.index("/chat/completions"):]
    if p.endswith("/responses"):
        return "openai", p[p.index("/responses"):]
    if p.endswith("/messages"):
        return "anthropic", p[p.index("/messages"):]
    if "/v1beta/" in p or "/v1/" in p and "generateContent" in p:
        # gemini: 取从 /v1beta 或 /v1 开始的部分
        for marker in ("/v1beta/", "/v1/"):
            if marker in p:
                return "gemini", p[p.index(marker):]
    return None, None


def _parse_usage(protocol, body_json, is_streaming, stream_events):
    """按协议解析 token 用量。"""
    if protocol == "openai":
        if is_streaming:
            return parse_openai_stream_events(stream_events)
        return parse_openai_response(body_json)
    if protocol == "anthropic":
        if is_streaming:
            return parse_anthropic_stream_events(stream_events)
        return parse_anthropic_response(body_json)
    if protocol == "gemini":
        if is_streaming:
            return parse_gemini_stream_events(stream_events)
        return parse_gemini_response(body_json)
    return None


def _extract_stream_events(chunks):
    """把流式响应累积成 SSE 事件列表（dict）。chunks 是 bytes 列表。"""
    events = []
    buffer = b""
    for chunk in chunks:
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            line = line.strip()
            if not line or line.startswith(b":"):
                continue
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    continue
                try:
                    events.append(json.loads(data.decode("utf-8")))
                except Exception:
                    pass
    return events


def _model_from_request(request_json, protocol):
    """从请求体提取请求模型。"""
    if not isinstance(request_json, dict):
        return None
    return request_json.get("model")


def handle_proxy_request(method, path, headers, body_bytes, base_url, provider_id,
                         provider_type, app_type, api_key, request_body_json=None):
    """
    转发请求并记账。返回 (status, response_bytes, is_streaming)。

    base_url: 上游真实地址（不含路径后缀）
    """
    protocol, suffix = _detect_protocol(path)
    if protocol is None:
        return 400, json.dumps({"error": "unsupported path"}), False

    # 构造上游 URL：base_url + suffix
    upstream_url = base_url.rstrip("/") + suffix
    start = time.time()

    # 转发请求（保留原始 Authorization 或换用 api_key）
    out_headers = {k: v for k, v in headers.items()
                   if k.lower() not in ("host", "content-length", "connection")}
    if api_key:
        out_headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(upstream_url, method=method,
                                 headers=out_headers, data=body_bytes or None)
    is_streaming = False
    try:
        # 判断是否流式请求
        try:
            req_body = json.loads(body_bytes) if body_bytes else {}
            is_streaming = bool(req_body.get("stream"))
        except Exception:
            req_body = None
        req_model = _model_from_request(req_body, protocol) if req_body else None

        with urllib.request.urlopen(req, timeout=600) as resp:
            status = resp.status
            # 累积响应（流式逐块读取以便透传 + 解析）
            chunks = []
            while True:
                try:
                    chunk = resp.read(65536)
                except Exception:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            response_bytes = b"".join(chunks)
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            response_bytes = e.read()
        except Exception:
            response_bytes = b""
    except Exception as e:
        return 502, json.dumps({"error": f"upstream error: {e}"}), False

    latency_ms = int((time.time() - start) * 1000)

    # 解析 usage 并记账
    try:
        body_json = None
        try:
            body_json = json.loads(response_bytes.decode("utf-8", "replace"))
        except Exception:
            body_json = None
        if is_streaming:
            events = _extract_stream_events(chunks if chunks else [response_bytes])
            usage = _parse_usage(protocol, None, True, events)
        else:
            usage = _parse_usage(protocol, body_json, False, [])

        # 模型归因
        model = usage.model or (body_json.get("model") if isinstance(body_json, dict) else None) \
            or req_model or "unknown"

        error_message = None
        if status >= 400:
            error_message = response_bytes.decode("utf-8", "replace")[:500]

        log_request(
            provider_id=provider_id, app_type=app_type, model=model or "unknown",
            request_model=req_model, pricing_model=None, usage=usage,
            cost_multiplier=1.0, latency_ms=latency_ms, first_token_ms=None,
            status_code=status, session_id=None, provider_type=provider_type,
            is_streaming=is_streaming, error_message=error_message,
        )
    except Exception:
        pass

    return status, response_bytes, is_streaming
