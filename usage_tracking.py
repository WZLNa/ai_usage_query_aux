# -*- coding: utf-8 -*-
"""
usage_tracking.py —— 用量统计与成本核算（复刻 cc-switch 的 Usage & Cost Tracking）

架构：
  1. 代理层：server.py 拦截 /proxy/{providerId}/v1/* 请求，解析上游响应的 usage，写入 SQLite
  2. 存储层：proxy_request_logs（明细）+ usage_daily_rollups（日聚合）+ model_pricing（定价）
  3. 查询层：summary / trends / provider_stats / model_stats / request_logs / detail / pricing

核心规则（对齐 cc-switch）：
  - token 全部来自上游响应 JSON 的 usage 字段，不自己数
  - OpenAI 格式: prompt_tokens / completion_tokens (+ prompt_tokens_details.cached_tokens / cache_write_tokens)
  - Anthropic 格式: input_tokens / output_tokens (+ cache_read_input_tokens / cache_creation_input_tokens)
  - Gemini 格式: usageMetadata.promptTokenCount / totalTokenCount (output=total-prompt) / cachedContentTokenCount
  - 成本 = Σ(tokens × 每百万单价 / 1e6)，total = base × cost_multiplier
  - billable_input = input - cache_read - cache_creation（仅 cache-inclusive 的 app 扣）
"""

import json
import os
import re
import sqlite3
import sys
import threading
import datetime

# 支持环境变量覆盖 DB 路径（便于测试/多实例）
# 打包为 exe 后：数据放 exe 所在目录（持久化）；源码运行：放当前目录
if getattr(sys, "frozen", False):  # PyInstaller 打包运行
    _DATA_DIR = os.path.dirname(sys.executable)
else:
    _DATA_DIR = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_DB = os.path.join(_DATA_DIR, "usage.db")
DB_PATH = os.environ.get("AI_USAGE_DB", _DEFAULT_DB)
_lock = threading.Lock()

CACHE_INCLUSIVE_APP_TYPES = ("codex", "gemini", "grokbuild")  # 这些 app 的 input 已含 cache 读写

# 内置定价 seed（每百万 token 美元）——对齐 cc-switch seed，可按需扩充
MODEL_PRICING_SEED = {
    "claude-sonnet-4-6":        {"input": 3, "output": 15, "cache_read": 0.30, "cache_write": 3.75},
    "claude-sonnet-4-5":        {"input": 3, "output": 15, "cache_read": 0.30, "cache_write": 3.75},
    "claude-opus-4-6":          {"input": 5, "output": 25, "cache_read": 0.50, "cache_write": 6.25},
    "claude-opus-4-5":          {"input": 5, "output": 25, "cache_read": 0.50, "cache_write": 6.25},
    "claude-3-7-sonnet":        {"input": 3, "output": 15, "cache_read": 0.30, "cache_write": 3.75},
    "claude-3-5-sonnet":        {"input": 3, "output": 15, "cache_read": 0.30, "cache_write": 3.75},
    "claude-3-5-haiku":         {"input": 0.80, "output": 4, "cache_read": 0.08, "cache_write": 1.0},
    "claude-3-haiku":           {"input": 0.25, "output": 1.25, "cache_read": 0.03, "cache_write": 0.30},
    "gpt-4o":                   {"input": 2.50, "output": 10, "cache_read": 1.25, "cache_write": 2.50},
    "gpt-4o-mini":              {"input": 0.15, "output": 0.60, "cache_read": 0.075, "cache_write": 0.15},
    "gpt-4.1":                  {"input": 2, "output": 8, "cache_read": 0.50, "cache_write": 2},
    "gpt-4.1-mini":             {"input": 0.40, "output": 1.60, "cache_read": 0.10, "cache_write": 0.40},
    "gpt-4.1-nano":             {"input": 0.10, "output": 0.40, "cache_read": 0.025, "cache_write": 0.10},
    "gpt-5":                    {"input": 1.25, "output": 10, "cache_read": 0.125, "cache_write": 1.25},
    "o1":                       {"input": 15, "output": 60, "cache_read": 7.50, "cache_write": 15},
    "o3-mini":                  {"input": 1.10, "output": 4.40, "cache_read": 0.55, "cache_write": 1.10},
    "o4-mini":                  {"input": 1.10, "output": 4.40, "cache_read": 0.55, "cache_write": 1.10},
    "gpt-3.5-turbo":            {"input": 0.50, "output": 1.50, "cache_read": 0, "cache_write": 0},
    "deepseek-chat":            {"input": 0.27, "output": 1.10, "cache_read": 0.07, "cache_write": 0.27},
    "deepseek-reasoner":        {"input": 0.55, "output": 2.19, "cache_read": 0.14, "cache_write": 0.55},
    "deepseek-v3":              {"input": 0.27, "output": 1.10, "cache_read": 0.07, "cache_write": 0.27},
    "deepseek-v3.1":            {"input": 0.27, "output": 1.10, "cache_read": 0.07, "cache_write": 0.27},
    "deepseek-v4":              {"input": 0.55, "output": 2.19, "cache_read": 0.14, "cache_write": 0.55},
    "gemini-2.5-pro":           {"input": 1.25, "output": 10, "cache_read": 0.3125, "cache_write": 2.50},
    "gemini-2.5-flash":         {"input": 0.30, "output": 2.50, "cache_read": 0.075, "cache_write": 0.60},
    "gemini-2.0-flash":         {"input": 0.10, "output": 0.40, "cache_read": 0.025, "cache_write": 0.10},
    "gemini-1.5-pro":           {"input": 1.25, "output": 5, "cache_read": 0.3125, "cache_write": 1.25},
    "gemini-1.5-flash":         {"input": 0.075, "output": 0.30, "cache_read": 0.01875, "cache_write": 0.075},
    "kimi-k2":                  {"input": 0.60, "output": 2.50, "cache_read": 0.60, "cache_write": 0.60},
    "qwen-max":                 {"input": 1.60, "output": 6.40, "cache_read": 1.60, "cache_write": 1.60},
    "qwen-plus":                {"input": 0.80, "output": 2, "cache_read": 0.80, "cache_write": 0.80},
    "glm-4-plus":               {"input": 0.50, "output": 2, "cache_read": 0.50, "cache_write": 0.50},
    "glm-4.5":                  {"input": 0.50, "output": 2, "cache_read": 0.50, "cache_write": 0.50},
    "moonshot-v1-8k":           {"input": 0.12, "output": 0.12, "cache_read": 0, "cache_write": 0},
    "moonshot-v1-32k":          {"input": 0.24, "output": 0.24, "cache_read": 0, "cache_write": 0},
    "moonshot-v1-128k":         {"input": 0.60, "output": 0.60, "cache_read": 0, "cache_write": 0},
    "grok-3":                   {"input": 3, "output": 15, "cache_read": 0.30, "cache_write": 3},
    "grok-3-mini":              {"input": 0.30, "output": 0.50, "cache_read": 0.03, "cache_write": 0.30},
    "grok-4":                   {"input": 3, "output": 15, "cache_read": 0.30, "cache_write": 3},
    "llama-3.3-70b":            {"input": 0.25, "output": 0.25, "cache_read": 0.025, "cache_write": 0.25},
}


class TokenUsage:
    """解析出的 token 用量（对齐 cc-switch TokenUsage）。"""
    def __init__(self, input_tokens=0, output_tokens=0, cache_read_tokens=0,
                 cache_creation_tokens=0, model=None, message_id=None):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_tokens = cache_read_tokens
        self.cache_creation_tokens = cache_creation_tokens
        self.model = model
        self.message_id = message_id

    def has_billable_tokens(self):
        return (self.input_tokens or self.output_tokens or
                self.cache_read_tokens or self.cache_creation_tokens) > 0

    def to_dict(self):
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "model": self.model,
            "message_id": self.message_id,
        }


# ===========================================================================
# Token 解析器（对齐 cc-switch parser.rs）
# ===========================================================================

def _fnum(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def parse_openai_response(body):
    """OpenAI Chat: usage.prompt_tokens / completion_tokens (+details)。"""
    if not isinstance(body, dict):
        return TokenUsage()
    u = body.get("usage")
    if not isinstance(u, dict):
        return TokenUsage()
    d = u.get("prompt_tokens_details") or {}
    input_tokens = _fnum(u.get("prompt_tokens"))
    cache_read = _fnum(d.get("cached_tokens")) or _fnum(u.get("cache_read_input_tokens"))
    cache_write = _fnum(d.get("cache_write_tokens")) or _fnum(u.get("cache_creation_input_tokens"))
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=_fnum(u.get("completion_tokens")),
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_write,
        model=body.get("model"),
        message_id=body.get("id"),
    )


def parse_openai_stream_events(events):
    """流式 OpenAI：从后往前找第一个含 usage 的 chunk。"""
    usage = TokenUsage()
    model = None
    mid = None
    for ev in reversed(events):
        if isinstance(ev, dict) and isinstance(ev.get("usage"), dict):
            u = ev["usage"]
            d = u.get("prompt_tokens_details") or {}
            usage = TokenUsage(
                input_tokens=_fnum(u.get("prompt_tokens")),
                output_tokens=_fnum(u.get("completion_tokens")),
                cache_read_tokens=_fnum(d.get("cached_tokens")) or _fnum(u.get("cache_read_input_tokens")),
                cache_creation_tokens=_fnum(d.get("cache_write_tokens")) or _fnum(u.get("cache_creation_input_tokens")),
                model=ev.get("model"),
            )
            break
        if not mid and isinstance(ev, dict):
            mid = ev.get("id") or mid
    usage.model = model
    usage.message_id = mid
    return usage


def parse_anthropic_response(body):
    """Anthropic: usage.input_tokens / output_tokens (+cache)。"""
    if not isinstance(body, dict):
        return TokenUsage()
    u = body.get("usage")
    if not isinstance(u, dict):
        return TokenUsage()
    return TokenUsage(
        input_tokens=_fnum(u.get("input_tokens")),
        output_tokens=_fnum(u.get("output_tokens")),
        cache_read_tokens=_fnum(u.get("cache_read_input_tokens")),
        cache_creation_tokens=_fnum(u.get("cache_creation_input_tokens")),
        model=body.get("model"),
        message_id=body.get("id"),
    )


def parse_anthropic_stream_events(events):
    """Anthropic 流式：message_start 取 input，message_delta 取 output。"""
    input_tokens = 0
    output_tokens = 0
    cache_read = 0
    cache_write = 0
    model = None
    mid = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "message_start":
            msg = ev.get("message") or {}
            u = msg.get("usage") or {}
            input_tokens = _fnum(u.get("input_tokens"))
            cache_read = _fnum(u.get("cache_read_input_tokens"))
            cache_write = _fnum(u.get("cache_creation_input_tokens"))
            model = msg.get("model") or model
            mid = msg.get("id") or mid
        elif etype == "message_delta":
            u = ev.get("usage") or {}
            output_tokens = _fnum(u.get("output_tokens"))
            # 部分厂商用 delta 修正 fresh input
            delta_in = _fnum(u.get("input_tokens"))
            if 0 < delta_in < input_tokens:
                input_tokens = delta_in
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_write,
        model=model,
        message_id=mid,
    )


def parse_gemini_response(body):
    """Gemini: usageMetadata.promptTokenCount / totalTokenCount，output=total-prompt。"""
    if not isinstance(body, dict):
        return TokenUsage()
    um = body.get("usageMetadata") or {}
    prompt = _fnum(um.get("promptTokenCount"))
    total = _fnum(um.get("totalTokenCount"))
    output = max(total - prompt, 0)
    model = body.get("modelVersion") or body.get("model")
    return TokenUsage(
        input_tokens=prompt,
        output_tokens=output,
        cache_read_tokens=_fnum(um.get("cachedContentTokenCount")),
        cache_creation_tokens=0,
        model=model,
        message_id=None,
    )


def parse_gemini_stream_events(events):
    """Gemini 流式：aggregate usageMetadata across chunks。"""
    prompt = 0
    total = 0
    cached = 0
    model = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        um = ev.get("usageMetadata") or {}
        if isinstance(um, dict):
            prompt = _fnum(um.get("promptTokenCount")) or prompt
            total = _fnum(um.get("totalTokenCount")) or total
            cached = _fnum(um.get("cachedContentTokenCount")) or cached
        model = ev.get("modelVersion") or model
    return TokenUsage(
        input_tokens=prompt,
        output_tokens=max(total - prompt, 0),
        cache_read_tokens=cached,
        cache_creation_tokens=0,
        model=model,
    )


# 协议 -> (响应解析器, 流式解析器)
PARSERS = {
    "openai": (parse_openai_response, parse_openai_stream_events),
    "anthropic": (parse_anthropic_response, parse_anthropic_stream_events),
    "gemini": (parse_gemini_response, parse_gemini_stream_events),
}


# ===========================================================================
# 成本计算（对齐 cc-switch calculator.rs）
# ===========================================================================

def calculate_cost(usage, pricing, cost_multiplier=1.0, input_includes_cache_read=False):
    """返回各分项成本 dict（美元）。"""
    million = 1_000_000.0
    p = pricing or {}
    input_rate = float(p.get("input", 0) or 0)
    output_rate = float(p.get("output", 0) or 0)
    cr_rate = float(p.get("cache_read", 0) or 0)
    cw_rate = float(p.get("cache_write", 0) or 0)

    if input_includes_cache_read:
        billable_input = max(usage.input_tokens - usage.cache_read_tokens - usage.cache_creation_tokens, 0)
    else:
        billable_input = usage.input_tokens

    input_cost = billable_input * input_rate / million
    output_cost = usage.output_tokens * output_rate / million
    cache_read_cost = usage.cache_read_tokens * cr_rate / million
    cache_creation_cost = usage.cache_creation_tokens * cw_rate / million
    base_total = input_cost + output_cost + cache_read_cost + cache_creation_cost
    total = base_total * cost_multiplier

    return {
        "input": round(input_cost, 6),
        "output": round(output_cost, 6),
        "cache_read": round(cache_read_cost, 6),
        "cache_creation": round(cache_creation_cost, 6),
        "total": round(total, 6),
        "billable_input": billable_input,
    }


# ===========================================================================
# 定价表
# ===========================================================================

def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """建表 + 索引 + seed 定价。"""
    with _lock:
        conn = _conn()
        try:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS proxy_request_logs (
                request_id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                model TEXT NOT NULL,
                request_model TEXT,
                pricing_model TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                input_token_semantics INTEGER NOT NULL DEFAULT 0,
                input_cost_usd TEXT NOT NULL DEFAULT '0',
                output_cost_usd TEXT NOT NULL DEFAULT '0',
                cache_read_cost_usd TEXT NOT NULL DEFAULT '0',
                cache_creation_cost_usd TEXT NOT NULL DEFAULT '0',
                total_cost_usd TEXT NOT NULL DEFAULT '0',
                latency_ms INTEGER NOT NULL,
                first_token_ms INTEGER,
                duration_ms INTEGER,
                status_code INTEGER NOT NULL,
                error_message TEXT,
                session_id TEXT,
                provider_type TEXT,
                is_streaming INTEGER NOT NULL DEFAULT 0,
                cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                created_at INTEGER NOT NULL,
                data_source TEXT NOT NULL DEFAULT 'proxy'
            );
            CREATE INDEX IF NOT EXISTS idx_logs_created ON proxy_request_logs(created_at);
            CREATE INDEX IF NOT EXISTS idx_logs_provider ON proxy_request_logs(provider_id, app_type);
            CREATE INDEX IF NOT EXISTS idx_logs_model ON proxy_request_logs(model);

            CREATE TABLE IF NOT EXISTS usage_daily_rollups (
                date TEXT NOT NULL,
                app_type TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                model TEXT NOT NULL,
                request_model TEXT NOT NULL DEFAULT '',
                pricing_model TEXT NOT NULL DEFAULT '',
                request_count INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                input_token_semantics INTEGER NOT NULL DEFAULT 0,
                total_cost_usd TEXT NOT NULL DEFAULT '0',
                avg_latency_ms INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (date, app_type, provider_id, model, request_model, pricing_model)
            );

            CREATE TABLE IF NOT EXISTS model_pricing (
                model_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                input_cost_per_million TEXT NOT NULL,
                output_cost_per_million TEXT NOT NULL,
                cache_read_cost_per_million TEXT NOT NULL DEFAULT '0',
                cache_creation_cost_per_million TEXT NOT NULL DEFAULT '0'
            );
            """)
            # seed 定价
            for mid, p in MODEL_PRICING_SEED.items():
                conn.execute(
                    "INSERT OR IGNORE INTO model_pricing VALUES (?,?,?,?,?,?)",
                    (mid, mid, str(p["input"]), str(p["output"]),
                     str(p.get("cache_read", 0)), str(p.get("cache_write", 0))))
            conn.commit()
        finally:
            conn.close()


def get_pricing(model_id):
    """查定价，返回 dict 或 None。"""
    if not model_id:
        return None
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM model_pricing WHERE model_id=?", (model_id,)).fetchone()
        if row is None:
            return None
        return {"input": float(row["input_cost_per_million"]),
                "output": float(row["output_cost_per_million"]),
                "cache_read": float(row["cache_read_cost_per_million"]),
                "cache_write": float(row["cache_creation_cost_per_million"]),
                "display_name": row["display_name"]}
    finally:
        conn.close()


def clean_model_id(model):
    """ID 归一化（对齐 clean_model_id_for_pricing）。"""
    if not model:
        return ""
    m = str(model)
    m = m.split("/")[-1]
    m = m.replace(":free", "")
    m = m.replace("@", "-").replace("[1m]", "").strip().lower()
    return m


def resolve_pricing(model, request_model=None, pricing_model=None):
    """按 pricing_model -> model -> request_model 顺序解析定价，支持前缀回退。"""
    for cand in (pricing_model, model, request_model):
        if not cand:
            continue
        clean = clean_model_id(cand)
        # 精确匹配
        p = get_pricing(clean)
        if p:
            return p, cand
        # 前缀回退：逐步去掉尾部段（如 deepseek-v4-flash -> deepseek-v4）
        parts = clean.split("-")
        for i in range(len(parts) - 1, 0, -1):
            prefix = "-".join(parts[:i])
            p = get_pricing(prefix)
            if p:
                return p, cand
    return None, model


def upsert_pricing(model_id, display_name, input_c, output_c, cache_read_c, cache_write_c):
    with _lock:
        conn = _conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO model_pricing VALUES (?,?,?,?,?,?)",
                (model_id, display_name or model_id, str(input_c), str(output_c),
                 str(cache_read_c or 0), str(cache_write_c or 0)))
            conn.commit()
        finally:
            conn.close()


def list_pricing():
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM model_pricing ORDER BY model_id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def delete_pricing(model_id):
    with _lock:
        conn = _conn()
        try:
            conn.execute("DELETE FROM model_pricing WHERE model_id=?", (model_id,))
            conn.commit()
        finally:
            conn.close()


def backfill_missing_costs(limit=200):
    """对 total_cost_usd=0 但有 token 的行按当前定价重算成本（对齐 cc-switch 回填）。"""
    with _lock:
        conn = _conn()
        try:
            rows = conn.execute("""
                SELECT request_id, app_type, model, request_model, pricing_model,
                       input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                       input_token_semantics, cost_multiplier
                FROM proxy_request_logs
                WHERE CAST(total_cost_usd AS REAL)=0
                  AND (input_tokens>0 OR output_tokens>0 OR cache_read_tokens>0 OR cache_creation_tokens>0)
                LIMIT ?
            """, (limit,)).fetchall()
            for r in rows:
                usage = TokenUsage(r["input_tokens"], r["output_tokens"],
                                   r["cache_read_tokens"], r["cache_creation_tokens"])
                input_includes = r["app_type"] in CACHE_INCLUSIVE_APP_TYPES
                pricing, used_model = resolve_pricing(r["pricing_model"] or None,
                                                      r["request_model"], r["model"])
                costs = calculate_cost(usage, pricing, float(r["cost_multiplier"] or 1.0),
                                       input_includes_cache_read=input_includes)
                conn.execute("""
                    UPDATE proxy_request_logs SET
                        input_cost_usd=?, output_cost_usd=?, cache_read_cost_usd=?,
                        cache_creation_cost_usd=?, total_cost_usd=?, pricing_model=?
                    WHERE request_id=?
                """, (str(costs["input"]), str(costs["output"]), str(costs["cache_read"]),
                      str(costs["cache_creation"]), str(costs["total"]),
                      used_model, r["request_id"]))
            conn.commit()
        finally:
            conn.close()


# ===========================================================================
# 记账写入（对齐 cc-switch logger.rs）
# ===========================================================================

def log_request(provider_id, app_type, model, request_model, pricing_model, usage,
                cost_multiplier, latency_ms, first_token_ms, status_code,
                session_id, provider_type, is_streaming, error_message=None,
                data_source="proxy", request_id=None, direct_cost=None, created_at=None):
    """写入一行请求日志，含成本计算。返回 request_id。
    direct_cost: 可选，若上游已提供费用（如 OpenCode），直接用总成本跳过定价计算。
    created_at: 可选，事件真实发生时间（Unix 秒）；缺省用当前时间。"""
    if request_id is None:
        request_id = f"{int(datetime.datetime.now().timestamp() * 1000)}-{os.urandom(4).hex()}"
    multiplier = float(cost_multiplier or 1.0)
    input_includes = app_type in CACHE_INCLUSIVE_APP_TYPES
    if direct_cost is not None:
        pricing = None
        costs = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0,
                 "total": float(direct_cost)}
        used_pricing_model = pricing_model or model
    else:
        pricing, used_pricing_model = resolve_pricing(pricing_model or None, request_model, model)
        costs = calculate_cost(usage, pricing, multiplier, input_includes_cache_read=input_includes)
    semantics = 2 if app_type in ("claude", "claude-desktop") else (1 if input_includes else 0)
    pricing_model_final = pricing_model or used_pricing_model or model
    created = int(created_at) if created_at else int(datetime.datetime.now().timestamp())

    with _lock:
        conn = _conn()
        try:
            conn.execute(
                """INSERT OR REPLACE INTO proxy_request_logs (
                    request_id, provider_id, app_type, model, request_model, pricing_model,
                    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                    input_token_semantics, input_cost_usd, output_cost_usd,
                    cache_read_cost_usd, cache_creation_cost_usd, total_cost_usd,
                    latency_ms, first_token_ms, duration_ms, status_code, error_message,
                    session_id, provider_type, is_streaming, cost_multiplier, created_at, data_source
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (request_id, provider_id, app_type, model or "", request_model or "",
                 pricing_model_final,
                 usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                 usage.cache_creation_tokens, semantics,
                 str(costs["input"]), str(costs["output"]), str(costs["cache_read"]),
                 str(costs["cache_creation"]), str(costs["total"]),
                 int(latency_ms or 0), int(first_token_ms) if first_token_ms is not None else None,
                 None, int(status_code or 0), error_message,
                 session_id, provider_type, 1 if is_streaming else 0, str(multiplier),
                 created, data_source))
            conn.commit()
        finally:
            conn.close()
    return request_id


# ===========================================================================
# 聚合查询（对齐 cc-switch usage_stats.rs）
# ===========================================================================

def _fresh_input_sql(alias):
    """fresh input 归一 SQL 片段。"""
    return (
        f"CASE WHEN {alias}.input_token_semantics = 2 THEN {alias}.input_tokens "
        f"WHEN {alias}.app_type IN ('codex','gemini','grokbuild') AND {alias}.input_token_semantics = 1 "
        f"AND {alias}.input_tokens >= ({alias}.cache_read_tokens + {alias}.cache_creation_tokens) "
        f"THEN {alias}.input_tokens - {alias}.cache_read_tokens - {alias}.cache_creation_tokens "
        f"WHEN {alias}.app_type IN ('codex','gemini','grokbuild') AND {alias}.input_token_semantics = 0 "
        f"AND {alias}.input_tokens >= {alias}.cache_read_tokens "
        f"THEN {alias}.input_tokens - {alias}.cache_read_tokens "
        f"ELSE {alias}.input_tokens END"
    )


def _where(start=None, end=None, app_type=None, provider_id=None, model=None, status=None):
    conds = []
    args = []

    def _safe_int(v):
        if v is None or v == "":
            return None
        try:
            return int(v)
        except (ValueError, TypeError):
            return None

    start = _safe_int(start)
    end = _safe_int(end)
    if start:
        conds.append("created_at >= ?"); args.append(start)
    if end:
        conds.append("created_at < ?"); args.append(end)
    if app_type:
        conds.append("app_type = ?"); args.append(app_type)
    if provider_id:
        conds.append("provider_id = ?"); args.append(provider_id)
    if model:
        conds.append("(model = ? OR pricing_model = ? OR request_model = ?)")
        args += [model, model, model]
    if status is not None:
        conds.append("status_code = ?"); args.append(int(status))
    return (" WHERE " + " AND ".join(conds)) if conds else "", args


def get_usage_summary(start=None, end=None, app_type=None, provider_id=None, model=None):
    backfill_missing_costs()
    where, args = _where(start, end, app_type, provider_id, model)
    conn = _conn()
    try:
        row = conn.execute(f"""
            SELECT COUNT(*) AS total_requests,
                   COALESCE(SUM(CAST(total_cost_usd AS REAL)),0) AS total_cost,
                   COALESCE(SUM({_fresh_input_sql('l')}),0) AS total_input,
                   COALESCE(SUM(output_tokens),0) AS total_output,
                   COALESCE(SUM(cache_read_tokens),0) AS total_cache_read,
                   COALESCE(SUM(cache_creation_tokens),0) AS total_cache_write,
                   COALESCE(SUM(CASE WHEN status_code>=200 AND status_code<300 THEN 1 ELSE 0 END),0) AS success_count
            FROM proxy_request_logs l{where}
        """, args).fetchone()
        d = dict(row)
        success_rate = (d["success_count"] / d["total_requests"] * 100) if d["total_requests"] else 0
        real_tokens = d["total_input"] + d["total_output"] + d["total_cache_write"] + d["total_cache_read"]
        cache_hit = (d["total_cache_read"] / (d["total_input"] + d["total_cache_write"] + d["total_cache_read"]) * 100) \
            if (d["total_input"] + d["total_cache_write"] + d["total_cache_read"]) else 0
        return {
            "total_requests": d["total_requests"],
            "total_cost": round(d["total_cost"], 6),
            "total_input_tokens": d["total_input"],
            "total_output_tokens": d["total_output"],
            "total_cache_read_tokens": d["total_cache_read"],
            "total_cache_creation_tokens": d["total_cache_write"],
            "real_total_tokens": real_tokens,
            "success_count": d["success_count"],
            "success_rate": round(success_rate, 2),
            "cache_hit_rate": round(cache_hit, 2),
        }
    finally:
        conn.close()


def get_daily_trends(start=None, end=None, app_type=None, provider_id=None, model=None):
    """≤24h 按小时分桶，>24h 按本地日分桶。"""
    now = int(datetime.datetime.now().timestamp())

    def _safe_int(v):
        if v is None or v == "":
            return None
        try:
            return int(v)
        except (ValueError, TypeError):
            return None

    start = _safe_int(start)
    end = _safe_int(end)
    if not start:
        start = now - 24 * 3600
    if not end:
        end = now
    where, args = _where(start, end, app_type, provider_id, model)
    conn = _conn()
    try:
        if end - start <= 24 * 3600:
            rows = conn.execute(f"""
                SELECT CAST((created_at - ?)/3600 AS INTEGER) AS bucket_idx,
                       COUNT(*) AS count,
                       COALESCE(SUM(CAST(total_cost_usd AS REAL)),0) AS cost,
                       COALESCE(SUM({_fresh_input_sql('l')}),0) AS input_tokens,
                       COALESCE(SUM(output_tokens),0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens),0) AS cache_read,
                       COALESCE(SUM(cache_creation_tokens),0) AS cache_write
                FROM proxy_request_logs l{where}
                GROUP BY bucket_idx ORDER BY bucket_idx
            """, [start] + args).fetchall()
            out = {}
            for r in rows:
                ts = start + r["bucket_idx"] * 3600
                out[ts] = dict(r)
            # 补空小时
            result = []
            cur = start - (start % 3600)
            while cur < end:
                entry = out.get(cur, {"count": 0, "cost": 0, "input_tokens": 0,
                                      "output_tokens": 0, "cache_read": 0, "cache_write": 0})
                result.append({
                    "time": cur, "date": datetime.datetime.fromtimestamp(cur).strftime("%m/%d %H:%M"),
                    "count": entry["count"], "cost": round(float(entry["cost"]), 6),
                    "input_tokens": entry["input_tokens"], "output_tokens": entry["output_tokens"],
                    "cache_read": entry["cache_read"], "cache_write": entry["cache_write"],
                })
                cur += 3600
            return result
        else:
            rows = conn.execute(f"""
                SELECT date(created_at,'unixepoch','localtime') AS bucket_date,
                       COUNT(*) AS count,
                       COALESCE(SUM(CAST(total_cost_usd AS REAL)),0) AS cost,
                       COALESCE(SUM({_fresh_input_sql('l')}),0) AS input_tokens,
                       COALESCE(SUM(output_tokens),0) AS output_tokens,
                       COALESCE(SUM(cache_read_tokens),0) AS cache_read,
                       COALESCE(SUM(cache_creation_tokens),0) AS cache_write
                FROM proxy_request_logs l{where}
                GROUP BY bucket_date ORDER BY bucket_date
            """, args).fetchall()
            result = []
            for r in rows:
                dt = datetime.datetime.strptime(r["bucket_date"], "%Y-%m-%d")
                result.append({
                    "time": int(dt.replace(hour=0).timestamp()),
                    "date": r["bucket_date"],
                    "count": r["count"], "cost": round(float(r["cost"]), 6),
                    "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
                    "cache_read": r["cache_read"], "cache_write": r["cache_write"],
                })
            return result
    finally:
        conn.close()


def get_provider_stats(start=None, end=None, app_type=None, model=None):
    where, args = _where(start, end, app_type, None, model)
    conn = _conn()
    try:
        rows = conn.execute(f"""
            SELECT provider_id, app_type,
                   COUNT(*) AS request_count,
                   COALESCE(SUM({_fresh_input_sql('l')} + output_tokens),0) AS total_tokens,
                   COALESCE(SUM(CAST(total_cost_usd AS REAL)),0) AS total_cost,
                   COALESCE(SUM(CASE WHEN status_code>=200 AND status_code<300 THEN 1 ELSE 0 END),0) AS success_count,
                   COALESCE(SUM(latency_ms),0) AS latency_sum
            FROM proxy_request_logs l{where}
            GROUP BY provider_id, app_type ORDER BY total_cost DESC
        """, args).fetchall()
        return [{
            "provider_id": r["provider_id"], "app_type": r["app_type"],
            "request_count": r["request_count"], "total_tokens": r["total_tokens"],
            "total_cost": round(float(r["total_cost"]), 6),
            "success_rate": round(r["success_count"] / r["request_count"] * 100, 2) if r["request_count"] else 0,
            "avg_latency_ms": round(r["latency_sum"] / r["request_count"]) if r["request_count"] else 0,
        } for r in rows]
    finally:
        conn.close()


def get_model_stats(start=None, end=None, app_type=None, provider_id=None):
    where, args = _where(start, end, app_type, provider_id, None)
    conn = _conn()
    try:
        rows = conn.execute(f"""
            SELECT COALESCE(NULLIF(pricing_model,''), model) AS effective_model,
                   COUNT(*) AS request_count,
                   COALESCE(SUM({_fresh_input_sql('l')} + output_tokens),0) AS total_tokens,
                   COALESCE(SUM(CAST(total_cost_usd AS REAL)),0) AS total_cost
            FROM proxy_request_logs l{where}
            GROUP BY effective_model ORDER BY total_cost DESC
        """, args).fetchall()
        return [{
            "model": r["effective_model"], "request_count": r["request_count"],
            "total_tokens": r["total_tokens"], "total_cost": round(float(r["total_cost"]), 6),
            "avg_cost_per_request": round(float(r["total_cost"]) / r["request_count"], 6) if r["request_count"] else 0,
        } for r in rows]
    finally:
        conn.close()


def get_request_logs(start=None, end=None, app_type=None, provider_id=None, model=None,
                     status=None, page=0, page_size=20):
    backfill_missing_costs()
    where, args = _where(start, end, app_type, provider_id, model, status)
    conn = _conn()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM proxy_request_logs l{where}", args).fetchone()["c"]
        rows = conn.execute(f"""
            SELECT * FROM proxy_request_logs l{where}
            ORDER BY created_at DESC LIMIT ? OFFSET ?
        """, args + [page_size, page * page_size]).fetchall()
        return {"total": total, "items": [dict(r) for r in rows], "page": page, "page_size": page_size}
    finally:
        conn.close()


def get_request_detail(request_id):
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT * FROM proxy_request_logs WHERE request_id=?", (request_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def init_all():
    """幂等初始化：建表 + seed。供 server 启动调用。"""
    init_db()
