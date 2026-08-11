# -*- coding: utf-8 -*-
"""
session_sync.py —— 会话日志导入（全局用量）

复刻 cc-switch 的会话日志导入：即使提供商未配置进本工具，只要本机
Claude Code / Codex / Gemini CLI 的会话日志有调用记录，也会被扫描并导入
proxy_request_logs，显示为 Claude (Session) / Codex (Session) / Gemini (Session)。

三条路径：
  Claude:  ~/.claude/projects/*.jsonl          JSONL，type=="assistant"，按 message.id 聚合
  Codex:   ~/.codex/sessions/YYYY/MM/DD/*.jsonl JSONL，token_count 事件（累计/精确值 → delta）
  Gemini:  ~/.gemini/tmp/*/chats/session-*.json JSON，messages[].tokens 独立，thoughts 并入 output

去重：
  - request_id 唯一（Claude: "session:{message.id}"; Codex: "codex_session:thread-v1:{thread}:{idx}";
    Gemini: "gemini_session:{sessionId}:{messageId}"）
  - 写前查 ±10 分钟内存在 data_source='proxy' 且 token 指纹相同的行则跳过
  - 文件级增量：记录 (mtime_nanos, line_offset)
"""

import json
import os
import re
import time
import glob as globmod
import datetime
import sqlite3

from usage_tracking import log_request, _conn, _lock

SESSION_DEDUP_WINDOW = 600  # ±10 分钟
SYNC_STATE_TABLE = "session_log_sync"

# 展示名（对齐 cc-switch）
SESSION_PROVIDER_LABELS = {
    "_session": "Claude (Session)",
    "_codex_session": "Codex (Session)",
    "_gemini_session": "Gemini (Session)",
    "_opencode_session": "OpenCode (Session)",
}


def _init_sync_table():
    with _lock:
        conn = _conn()
        try:
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS {SYNC_STATE_TABLE} (
                    file_path TEXT PRIMARY KEY,
                    mtime_nanos INTEGER NOT NULL,
                    line_offset INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.commit()
        finally:
            conn.close()


def _get_sync_state(file_path):
    conn = _conn()
    try:
        row = conn.execute(
            f"SELECT mtime_nanos, line_offset FROM {SYNC_STATE_TABLE} WHERE file_path=?",
            (file_path,)).fetchone()
        return (row["mtime_nanos"], row["line_offset"]) if row else None
    finally:
        conn.close()


def _save_sync_state(file_path, mtime_nanos, line_offset):
    with _lock:
        conn = _conn()
        try:
            conn.execute(
                f"INSERT OR REPLACE INTO {SYNC_STATE_TABLE} (file_path, mtime_nanos, line_offset) VALUES (?,?,?)",
                (file_path, mtime_nanos, line_offset))
            conn.commit()
        finally:
            conn.close()


def _now():
    return int(datetime.datetime.now().timestamp())


def _ts_to_unix(ts_str):
    """RFC3339 -> unix 秒。解析失败返回 None。"""
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return None


# ===========================================================================
# 去重：写前检查 ±10 分钟内是否有指纹匹配的 proxy 行
# ===========================================================================

def _has_matching_proxy_log(app_type, model, usage_dict, created_at):
    conn = _conn()
    try:
        row = conn.execute("""
            SELECT 1 FROM proxy_request_logs
            WHERE data_source='proxy' AND status_code>=200 AND status_code<300
              AND app_type IN (?, ?)
              AND input_tokens=? AND output_tokens=? AND cache_read_tokens=?
              AND cache_creation_tokens IN (0, ?)
              AND created_at BETWEEN ? AND ?
              AND lower(COALESCE(NULLIF(model,''),'unknown')) IN (lower(?), 'unknown')
            LIMIT 1
        """, (
            app_type, "claude-desktop" if app_type == "claude" else app_type,
            usage_dict["input_tokens"], usage_dict["output_tokens"], usage_dict["cache_read_tokens"],
            usage_dict["cache_creation_tokens"],
            created_at - SESSION_DEDUP_WINDOW, created_at + SESSION_DEDUP_WINDOW,
            model,
        )).fetchone()
        return row is not None
    finally:
        conn.close()


def _insert_session_log(request_id, provider_id, app_type, model, usage_dict, created_at,
                        data_source, session_id=None):
    """写前去重（request_id 已存在 / 指纹匹配 proxy 行），否则插入。"""
    if not any(usage_dict.get(k, 0) > 0 for k in
               ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")):
        return False
    conn = _conn()
    try:
        exists = conn.execute("SELECT 1 FROM proxy_request_logs WHERE request_id=?",
                              (request_id,)).fetchone()
        if exists:
            # 已有记录（可能来自 proxy 记账同 id），跳过
            return False
        # 指纹去重：±10 分钟内存在匹配的 proxy 行则跳过
        if _has_matching_proxy_log(app_type, model, usage_dict, created_at):
            return False
    finally:
        conn.close()
    log_request(
        provider_id=provider_id, app_type=app_type, model=model or "unknown",
        request_model=None, pricing_model=None, usage=_UsageLike(**usage_dict),
        cost_multiplier=1.0, latency_ms=0, first_token_ms=None, status_code=200,
        session_id=session_id, provider_type=None, is_streaming=False,
        data_source=data_source, request_id=request_id, created_at=created_at,
    )
    return True


class _UsageLike:
    """包装 dict 成 TokenUsage 兼容对象（log_request 只读属性）。"""
    def __init__(self, **kwargs):
        self.input_tokens = kwargs.get("input_tokens", 0)
        self.output_tokens = kwargs.get("output_tokens", 0)
        self.cache_read_tokens = kwargs.get("cache_read_tokens", 0)
        self.cache_creation_tokens = kwargs.get("cache_creation_tokens", 0)


# ===========================================================================
# Claude Code 会话日志
# ===========================================================================

def collect_claude_jsonl_files(projects_dir):
    """收集 3 层目录的 jsonl：主会话 / subagents / workflows。"""
    files = []
    for pattern in ("*.jsonl", "*/*.jsonl", "*/*/subagents/*.jsonl",
                    "*/*/subagents/workflows/wf_*/*.jsonl"):
        files.extend(globmod.glob(os.path.join(projects_dir, pattern)))
    return sorted(set(files))


def sync_claude_session_logs(projects_dir=None):
    """扫描 Claude Code 会话日志，返回导入条数。"""
    _init_sync_table()
    projects_dir = projects_dir or os.path.expanduser("~/.claude/projects")
    if not os.path.isdir(projects_dir):
        return {"Claude": 0}
    total = 0
    for fp in collect_claude_jsonl_files(projects_dir):
        total += _sync_claude_single_file(fp)
    return {"Claude": total}


def _sync_claude_single_file(fp):
    try:
        mtime_nanos = int(os.stat(fp).st_mtime_ns)
        state = _get_sync_state(fp)
        if state and state[0] == mtime_nanos:
            return 0
        # 始终从文件头重扫 + message.id 聚合（对齐 cc-switch）。
        # 不用 line_offset 增量：同一 message 可能跨多行（快照行+最终块），
        # 增量读取会在边界截断导致只导入低 token 快照且无法覆盖。
        messages = {}  # message.id -> parsed
        session_id = None
        last_offset = 0
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            offset = 0
            while True:
                line = f.readline()
                if not line:
                    break
                offset += 1
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict) or obj.get("type") != "assistant":
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                    continue
                if session_id is None:
                    session_id = obj.get("sessionId")
                mid = msg.get("id")
                if not mid:
                    continue
                u = msg["usage"]
                parsed = {
                    "model": msg.get("model") or "unknown",
                    "input_tokens": _int(u.get("input_tokens")),
                    "output_tokens": _int(u.get("output_tokens")),
                    "cache_read_tokens": _int(u.get("cache_read_input_tokens")),
                    "cache_creation_tokens": _int(u.get("cache_creation_input_tokens")),
                    "stop_reason": msg.get("stop_reason"),
                    "created_at": _ts_to_unix(obj.get("timestamp")) or _now(),
                }
                existing = messages.get(mid)
                if existing is None:
                    messages[mid] = parsed
                else:
                    # stop_reason 优先；否则取 output 更大
                    if parsed["stop_reason"] and not existing["stop_reason"]:
                        messages[mid] = parsed
                    elif parsed["stop_reason"] == existing["stop_reason"] or \
                            (parsed["stop_reason"] and existing["stop_reason"]):
                        if parsed["output_tokens"] > existing["output_tokens"]:
                            messages[mid] = parsed
                last_offset = offset
        if not messages:
            _save_sync_state(fp, mtime_nanos, last_offset)
            return 0
        imported = 0
        for mid, p in messages.items():
            created = p["created_at"]
            usage = {k: p[k] for k in ("input_tokens", "output_tokens",
                                       "cache_read_tokens", "cache_creation_tokens")}
            if _insert_session_log(
                    f"session:{mid}", "_session", "claude", p["model"], usage,
                    created, "session_log", session_id=session_id):
                imported += 1
        _save_sync_state(fp, mtime_nanos, last_offset)
        return imported
    except Exception:
        return 0


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


# ===========================================================================
# Codex 会话日志
# ===========================================================================

def collect_codex_session_files(codex_dir):
    files = globmod.glob(os.path.join(codex_dir, "sessions", "*", "*", "*", "*.jsonl"))
    files += globmod.glob(os.path.join(codex_dir, "archived_sessions", "*.jsonl"))
    return sorted(set(files))


def _thread_id_from_filename(fp):
    base = os.path.splitext(os.path.basename(fp))[0]
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", base)
    return m.group(1) if m else base


def sync_codex_usage(codex_dir=None):
    """扫描 Codex 会话日志。total_token_usage 是累计值，last_token_usage 是精确单次值。"""
    _init_sync_table()
    codex_dir = codex_dir or os.path.expanduser("~/.codex")
    if not os.path.isdir(codex_dir):
        return {"Codex": 0}
    total = 0
    for fp in collect_codex_session_files(codex_dir):
        total += _sync_codex_single_file(fp)
    return {"Codex": total}


def _sync_codex_single_file(fp):
    try:
        mtime_nanos = int(os.stat(fp).st_mtime_ns)
        state = _get_sync_state(fp)
        if state and state[0] == mtime_nanos:
            return 0
        start_offset = state[1] if state else 0
        thread_id = _thread_id_from_filename(fp)
        # 会话累计高水位
        total_hw = {"input": 0, "cached": 0, "output": 0}
        prev_sig = None
        imported = 0
        last_offset = start_offset
        event_index = 0
        current_model = None
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(start_offset):
                f.readline()
            offset = start_offset
            while True:
                line = f.readline()
                if not line:
                    break
                offset += 1
                last_offset = offset
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                ev_type = obj.get("type")
                payload = obj.get("payload") or {}
                ts = _ts_to_unix(obj.get("timestamp"))
                if ev_type == "turn_context":
                    # 记录当前模型
                    m = (payload.get("model") or (payload.get("info") or {}).get("model"))
                    if m:
                        current_model = m
                    continue
                if ev_type == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info") or {}
                    total_usage = info.get("total_token_usage") or {}
                    last_usage = info.get("last_token_usage")
                    total = {
                        "input": _int(total_usage.get("input_tokens")),
                        "cached": _int(total_usage.get("cached_input_tokens")) or
                                  _int(total_usage.get("cache_read_input_tokens")),
                        "output": _int(total_usage.get("output_tokens")),
                    }
                    if last_usage and isinstance(last_usage, dict):
                        delta = {
                            "input": _int(last_usage.get("input_tokens")),
                            "cached": _int(last_usage.get("cached_input_tokens")) or
                                      _int(last_usage.get("cache_read_input_tokens")),
                            "output": _int(last_usage.get("output_tokens")),
                        }
                    else:
                        # 累计高水位相减
                        delta = {
                            "input": max(total["input"] - total_hw["input"], 0),
                            "cached": max(total["cached"] - total_hw["cached"], 0),
                            "output": max(total["output"] - total_hw["output"], 0),
                        }
                        total_hw = {k: max(total_hw[k], total[k]) for k in total_hw}
                    # 重复快照过滤（限流刷新重复发相同 token）
                    sig = (total["input"], total["cached"], total["output"])
                    if sig == prev_sig and sig == (total_hw["input"], total_hw["cached"], total_hw["output"]):
                        delta = {"input": 0, "cached": 0, "output": 0}
                    prev_sig = sig
                    if not any(delta.values()):
                        continue
                    # model 从最近的 turn_context 事件取
                    model = current_model or info.get("model") or "unknown"
                    usage = {
                        "input_tokens": delta["input"],
                        "output_tokens": delta["output"],
                        "cache_read_tokens": min(delta["cached"], delta["input"]),
                        "cache_creation_tokens": 0,
                    }
                    created = ts or _now()
                    if _insert_session_log(
                            f"codex_session:thread-v1:{thread_id}:{event_index}",
                            "_codex_session", "codex", model, usage, created,
                            "codex_session", session_id=thread_id):
                        imported += 1
                        event_index += 1
        _save_sync_state(fp, mtime_nanos, last_offset)
        return imported
    except Exception:
        return 0


# ===========================================================================
# Gemini CLI 会话日志（JSON 文件）
# ===========================================================================

def collect_gemini_session_files(gemini_dir):
    files = globmod.glob(os.path.join(gemini_dir, "tmp", "*", "chats", "session-*.json"))
    return sorted(set(files))


def sync_gemini_usage(gemini_dir=None):
    _init_sync_table()
    gemini_dir = gemini_dir or os.path.expanduser("~/.gemini")
    if not os.path.isdir(gemini_dir):
        return {"Gemini": 0}
    total = 0
    for fp in collect_gemini_session_files(gemini_dir):
        total += _sync_gemini_single_file(fp)
    return {"Gemini": total}


def _sync_gemini_single_file(fp):
    try:
        mtime_nanos = int(os.stat(fp).st_mtime_ns)
        state = _get_sync_state(fp)
        if state and state[0] == mtime_nanos:
            return 0
        imported = 0
        with open(fp, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        session_id = data.get("sessionId") or os.path.splitext(os.path.basename(fp))[0]
        for msg in data.get("messages", []) or []:
            if not isinstance(msg, dict) or msg.get("type") != "gemini":
                continue
            tokens = msg.get("tokens") or {}
            input_t = _int(tokens.get("input"))
            output_t = _int(tokens.get("output")) + _int(tokens.get("thoughts"))  # thoughts 并入 output
            cached_t = _int(tokens.get("cached"))
            if input_t == 0 and output_t == 0 and cached_t == 0:
                continue
            model = msg.get("model") or "unknown"
            mid = msg.get("id") or f"{int(mtime_nanos)}-{input_t}-{output_t}"
            created = _ts_to_unix(msg.get("timestamp")) or _now()
            usage = {
                "input_tokens": input_t,
                "output_tokens": output_t,
                "cache_read_tokens": cached_t,
                "cache_creation_tokens": 0,
            }
            if _insert_session_log(
                    f"gemini_session:{session_id}:{mid}", "_gemini_session",
                    "gemini", model, usage, created, "gemini_session",
                    session_id=session_id):
                imported += 1
        _save_sync_state(fp, mtime_nanos, 0)  # JSON 文件整体重读
        return imported
    except Exception:
        return 0


# ===========================================================================
# OpenCode 会话日志（SQLite 数据库）
#   路径: ~/.local/share/opencode/opencode.db
#   表:   session(id) / message(session_id, data JSON)
#   data 里 role="assistant" 且有 tokens、time.completed 的消息才计入
#   tokens: input/output/reasoning/cache.read/cache.write；output 含 reasoning
#   cost: opencode 自带费用，>0 直接用；否则按定价计算
# ===========================================================================

def _opencode_db_path():
    # Windows / macOS / Linux 的 XDG 数据目录
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        cands = [
            os.path.join(base, "opencode", "opencode.db"),
            os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db"),
        ]
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        cands = [
            os.path.join(base, "opencode", "opencode.db"),
            os.path.join(os.path.expanduser("~"), ".config", "opencode", "opencode.db"),
        ]
    for c in cands:
        if os.path.exists(c):
            return c
    return None


def sync_opencode_usage(db_path=None):
    """从 opencode.db 导入 assistant 消息 token 用量。"""
    _init_sync_table()
    if not db_path:
        db_path = _opencode_db_path()
    if not db_path or not os.path.exists(db_path):
        return {"OpenCode": 0}
    try:
        mtime_nanos = int(os.stat(db_path).st_mtime_ns)
        state = _get_sync_state(db_path)
        if state and state[0] == mtime_nanos:
            return {"OpenCode": 0}
    except Exception:
        return {"OpenCode": 0}

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        sessions = conn.execute(
            "SELECT s.id FROM session s ORDER BY s.time_updated").fetchall()
        imported = 0
        for sess in sessions:
            sid = sess["id"]
            msgs = conn.execute(
                "SELECT id, data FROM message WHERE session_id=? ORDER BY time_created",
                (sid,)).fetchall()
            for m in msgs:
                try:
                    data = json.loads(m["data"])
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("role") != "assistant":
                    continue
                tokens = data.get("tokens")
                if not isinstance(tokens, dict):
                    continue
                # 跳过未完成的消息
                tm = data.get("time")
                if not isinstance(tm, dict) or tm.get("completed") is None:
                    continue
                input_t = _int(tokens.get("input"))
                output_t = _int(tokens.get("output"))
                reasoning_t = _int(tokens.get("reasoning"))
                cache = tokens.get("cache") or {}
                cache_read = _int(cache.get("read")) if isinstance(cache, dict) else 0
                cache_write = _int(cache.get("write")) if isinstance(cache, dict) else 0
                if input_t == 0 and output_t == 0 and reasoning_t == 0 \
                        and cache_read == 0 and cache_write == 0:
                    continue
                model = data.get("modelID") or "unknown"
                cost = 0.0
                try:
                    cost = float(data.get("cost") or 0)
                except Exception:
                    cost = 0.0
                created_ms = tm.get("created")
                if created_ms:
                    created = int(created_ms) // 1000  # 毫秒 -> 秒
                else:
                    created = _now()
                output_total = output_t + reasoning_t  # reasoning 并入 output 计费
                rid = f"opencode_session:{sid}:{m['id']}"
                usage = {
                    "input_tokens": input_t,
                    "output_tokens": output_total,
                    "cache_read_tokens": cache_read,
                    "cache_creation_tokens": cache_write,
                }
                # OpenCode 自带 cost 则直接用，否则走定价计算
                if cost > 0:
                    ok = _insert_opencode_log(rid, model, usage, created, sid, cost)
                else:
                    ok = _insert_session_log(rid, "_opencode_session", "opencode",
                                             model, usage, created, "opencode_session",
                                             session_id=sid)
                if ok:
                    imported += 1
        conn.close()
        _save_sync_state(db_path, mtime_nanos, 0)
        return {"OpenCode": imported}
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return {"OpenCode": 0}


def _insert_opencode_log(request_id, model, usage_dict, created_at, session_id, cost):
    """OpenCode 自带 cost 的插入（跳过指纹去重中的 cache_creation 匹配）。"""
    if not any(usage_dict.get(k, 0) > 0 for k in
               ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")):
        return False
    conn = _conn()
    try:
        exists = conn.execute("SELECT 1 FROM proxy_request_logs WHERE request_id=?",
                              (request_id,)).fetchone()
        if exists:
            return False
        if _has_matching_proxy_log("opencode", model, usage_dict, created_at):
            return False
    finally:
        conn.close()
    log_request(
        provider_id="_opencode_session", app_type="opencode", model=model or "unknown",
        request_model=None, pricing_model=None, usage=_UsageLike(**usage_dict),
        cost_multiplier=1.0, latency_ms=0, first_token_ms=None, status_code=200,
        session_id=session_id, provider_type=None, is_streaming=False,
        data_source="opencode_session", request_id=request_id, direct_cost=cost,
        created_at=created_at,
    )
    return True


# ===========================================================================
# 统一入口
# ===========================================================================

def sync_all(projects_dir=None, codex_dir=None, gemini_dir=None, opencode_db=None):
    """同步全部会话日志，返回各来源导入条数。"""
    _init_sync_table()
    result = {}
    result.update(sync_claude_session_logs(projects_dir))
    result.update(sync_codex_usage(codex_dir))
    result.update(sync_gemini_usage(gemini_dir))
    result.update(sync_opencode_usage(opencode_db))
    return result


def rebuild_codex_usage(codex_dir=None):
    """重建 Codex 用量：清空 codex_session 数据与同步游标后重新导入。"""
    with _lock:
        conn = _conn()
        try:
            conn.execute("DELETE FROM proxy_request_logs WHERE data_source='codex_session'")
            conn.execute(f"DELETE FROM {SYNC_STATE_TABLE} WHERE file_path LIKE '%sessions%'")
            conn.execute(f"DELETE FROM {SYNC_STATE_TABLE} WHERE file_path LIKE '%archived_sessions%'")
            conn.commit()
        finally:
            conn.close()
    return sync_codex_usage(codex_dir)
