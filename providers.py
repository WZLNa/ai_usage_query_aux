# -*- coding: utf-8 -*-
"""
providers.py —— AI 服务商余额 / TokenPlan 用量查询适配器注册表

对齐 cc-switch 的用量查询能力，内置适配器清单：

  [余额类]        deepseek / stepfun / siliconflow / openrouter / novita
  [Coding Plan]   kimi / zhipu(国内·国际·团队) / minimax / zenmux / volcengine
  [官方订阅]      claude_official / codex_official / gemini_official / grok_build / github_copilot / opencode_go
  [网关类]        newapi / openai_billing / custom_http

如何新增一个提供商（推荐方式一）：
------------------------------------------------------------
方式一（在代码里新增适配器）：
    1. 在本文件末尾新增一个类，继承 ProviderAdapter
    2. 实现 query(self, cfg) 方法，返回归一化结果
    3. 用 @register("类型id", "显示名称") 装饰即可

方式二（配置里用通用适配器，无需写代码）：
    使用 "custom_http" / "openai_billing" / "newapi" 适配器即可。
"""

import json
import os
import re
import struct
import hmac
import hashlib
import datetime
import urllib.request
import urllib.error
import urllib.parse


# ---------------------------------------------------------------------------
# 归一化结果结构
#   成功: {"ok": True,  "rows": [{"label": "...", "value": "...", "unit": "...", "emph": True}]}
#   失败: {"ok": False, "error": "具体的错误信息"}
# ---------------------------------------------------------------------------


class ProviderAdapter:
    """所有适配器的基类。子类需实现 query() 并声明 fields 表单字段。"""

    type_id = "base"      # 唯一标识，注册时使用
    name = "基类"          # 显示名称
    description = ""      # 说明
    # 配置表单字段：{key,label,type(text|password|number|select),required,placeholder,options,default}
    fields = []

    def query(self, cfg):
        """cfg 是用户在前端填写的配置 dict。返回归一化结果 dict。"""
        raise NotImplementedError

    # ---- 工具方法 ----
    @staticmethod
    def _http(method, url, headers=None, body=None, raw_body=None, timeout=30):
        """
        发送 HTTP 请求。
        body:  dict -> 自动 JSON 序列化
        raw_body: bytes -> 原样发送（用于 gRPC-web 等）
        返回 (status, raw_bytes)。出错抛异常。
        """
        req = urllib.request.Request(url, method=method, headers=headers or {})
        data = None
        if raw_body is not None:
            data = raw_body
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:
            raise RuntimeError(f"网络请求失败: {e}")

    @staticmethod
    def _parse_resp(raw, status=None):
        """把响应字节解析为 JSON 或文本。"""
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", "replace")
        else:
            text = str(raw)
        try:
            return json.loads(text)
        except Exception:
            return text

    @staticmethod
    def _f64(data, path, default=0.0):
        """兼容数字 / 字符串的数字字段提取，支持 a.b[0].c 路径。"""
        cur = data
        if isinstance(path, str):
            for m in re.finditer(r"([^.\[\]]+)|\[(\d+)\]", path):
                if m.group(1):
                    if isinstance(cur, dict):
                        cur = cur.get(m.group(1))
                    else:
                        return default
                else:
                    idx = int(m.group(2))
                    if isinstance(cur, list) and idx < len(cur):
                        cur = cur[idx]
                    else:
                        return default
        elif isinstance(path, (list, tuple)):
            for seg in path:
                if isinstance(seg, int):
                    if isinstance(cur, list) and seg < len(cur):
                        cur = cur[seg]
                    else:
                        return default
                else:
                    if isinstance(cur, dict):
                        cur = cur.get(seg)
                    else:
                        return default
        if cur is None:
            return default
        if isinstance(cur, (int, float)):
            return float(cur)
        if isinstance(cur, str):
            try:
                return float(cur)
            except Exception:
                return default
        return default

    @staticmethod
    def _fmt_ts(ts):
        """时间戳 -> ISO8601 字符串。兼容秒 / 毫秒 / 字符串。"""
        if ts is None:
            return None
        if isinstance(ts, str):
            return ts
        try:
            ts = float(ts)
        except Exception:
            return None
        if ts > 1e12:  # 毫秒
            ts /= 1000.0
        try:
            return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            return None

    @staticmethod
    def _read_token_file(path, *keys):
        """读取本地凭据文件（JSON），沿 keys 查找 token。找不到返回 None。"""
        path = os.path.expanduser(path)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        cur = data
        for k in keys:
            if isinstance(cur, dict):
                cur = cur.get(k)
            else:
                return None
        return cur if isinstance(cur, str) else None


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------
_REGISTRY = {}


def register(type_id, name, description=""):
    """类装饰器：把适配器类注册到全局注册表。"""
    def deco(cls):
        cls.type_id = type_id
        cls.name = name
        cls.description = description
        _REGISTRY[type_id] = cls
        return cls
    return deco


def get_adapter_class(type_id):
    return _REGISTRY.get(type_id)


def all_adapters():
    """返回 {type_id: {"name","description","fields"}} 供前端渲染配置表单。"""
    out = {}
    for tid, cls in _REGISTRY.items():
        out[tid] = {"name": cls.name, "description": cls.description, "fields": cls.fields}
    return out


# ===========================================================================
# 一、余额类
# ===========================================================================

# ---------------------------------------------------------------------------
# Deepseek
#   GET https://api.deepseek.com/user/balance
# ---------------------------------------------------------------------------
@register("deepseek", "Deepseek", "Deepseek 官方余额（user/balance）")
class DeepseekAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
        {"key": "base_url", "label": "接口地址(可选)", "type": "text", "required": False,
         "placeholder": "https://api.deepseek.com", "default": "https://api.deepseek.com"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
        status, raw = self._http("GET", f"{base}/user/balance",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "返回格式异常"}
        rows = []
        for b in data.get("balance_infos", []):
            cur = b.get("currency", "CNY")
            rows.append({"label": f"总余额 ({cur})", "value": str(b.get("total_balance", "-")),
                         "unit": cur, "emph": True})
            rows.append({"label": "赠送额度", "value": str(b.get("granted_balance", "-")), "unit": cur})
            rows.append({"label": "充值额度", "value": str(b.get("topped_up_balance", "-")), "unit": cur})
        if not rows:
            rows.append({"label": "状态", "value": "可用" if data.get("is_available") else "不可用", "unit": ""})
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# StepFun 阶跃星辰
#   GET https://api.stepfun.com/v1/accounts   -> 顶层 balance
# ---------------------------------------------------------------------------
@register("stepfun", "StepFun 阶跃星辰", "余额（/v1/accounts，顶层 balance）")
class StepFunAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
        {"key": "base_url", "label": "接口地址(可选)", "type": "text", "required": False,
         "placeholder": "https://api.stepfun.com", "default": "https://api.stepfun.com"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://api.stepfun.com").rstrip("/")
        status, raw = self._http("GET", f"{base}/v1/accounts",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        balance = self._f64(data, "balance")
        return {"ok": True, "rows": [
            {"label": "余额", "value": f"{balance:.2f}", "unit": "CNY", "emph": True}]}


# ---------------------------------------------------------------------------
# SiliconFlow 硅基流动（国内 / 国际）
#   GET {base}/v1/user/info   -> data.totalBalance
# ---------------------------------------------------------------------------
@register("siliconflow", "SiliconFlow 硅基流动", "余额（/v1/user/info，data.totalBalance）")
class SiliconFlowAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
        {"key": "base_url", "label": "接口地址", "type": "select", "required": True,
         "options": [
             {"value": "https://api.siliconflow.cn", "label": "国内 (api.siliconflow.cn) CNY"},
             {"value": "https://api.siliconflow.com", "label": "国际 (api.siliconflow.com) USD"},
         ], "default": "https://api.siliconflow.cn"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://api.siliconflow.cn").rstrip("/")
        status, raw = self._http("GET", f"{base}/v1/user/info",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        d = data.get("data") if isinstance(data, dict) else None
        if d is None:
            return {"ok": False, "error": "响应缺少 data 字段"}
        balance = self._f64(d, "totalBalance")
        is_intl = "siliconflow.com" in base
        return {"ok": True, "rows": [
            {"label": "余额", "value": f"{balance:.2f}", "unit": "USD" if is_intl else "CNY", "emph": True}]}


# ---------------------------------------------------------------------------
# OpenRouter
#   GET https://openrouter.ai/api/v1/credits
#   remaining = total_credits - total_usage
# ---------------------------------------------------------------------------
@register("openrouter", "OpenRouter", "余额（/api/v1/credits，总额度-已用）")
class OpenRouterAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-or-..."},
        {"key": "base_url", "label": "接口地址(可选)", "type": "text", "required": False,
         "placeholder": "https://openrouter.ai", "default": "https://openrouter.ai"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://openrouter.ai").rstrip("/")
        status, raw = self._http("GET", f"{base}/api/v1/credits",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        d = data.get("data", data) if isinstance(data, dict) else {}
        total = self._f64(d, "total_credits")
        used = self._f64(d, "total_usage")
        remaining = total - used
        return {"ok": True, "rows": [
            {"label": "剩余", "value": f"{remaining:.2f}", "unit": "USD", "emph": True},
            {"label": "总额度", "value": f"{total:.2f}", "unit": "USD"},
            {"label": "已用", "value": f"{used:.2f}", "unit": "USD"},
        ]}


# ---------------------------------------------------------------------------
# Novita AI
#   GET https://api.novita.ai/v3/user/balance
#   availableBalance 单位 0.0001 USD，需 ÷10000
# ---------------------------------------------------------------------------
@register("novita", "Novita AI", "余额（/v3/user/balance，availableBalance÷10000）")
class NovitaAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
        {"key": "base_url", "label": "接口地址(可选)", "type": "text", "required": False,
         "placeholder": "https://api.novita.ai", "default": "https://api.novita.ai"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://api.novita.ai").rstrip("/")
        status, raw = self._http("GET", f"{base}/v3/user/balance",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        available = self._f64(data, "availableBalance") / 10000.0
        return {"ok": True, "rows": [
            {"label": "可用余额", "value": f"{available:.4f}", "unit": "USD", "emph": True}]}


# ===========================================================================
# 二、Coding Plan / Token Plan
# ===========================================================================

# ---------------------------------------------------------------------------
# Kimi For Coding
#   GET https://api.kimi.com/coding/v1/usages
#   5 小时窗口: limits[].detail.{limit,remaining,resetTime}
#   周窗口:     usage.{limit,remaining,resetTime}
# ---------------------------------------------------------------------------
@register("kimi", "Kimi For Coding", "Kimi 编程套餐（/coding/v1/usages）")
class KimiAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
        {"key": "base_url", "label": "接口地址(可选)", "type": "text", "required": False,
         "placeholder": "https://api.kimi.com", "default": "https://api.kimi.com"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://api.kimi.com").rstrip("/")
        status, raw = self._http("GET", f"{base}/coding/v1/usages",
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "返回格式异常"}
        rows = []
        for i, lim in enumerate(data.get("limits", []) or []):
            det = lim.get("detail") if isinstance(lim, dict) else None
            if not isinstance(det, dict):
                continue
            limit = self._f64(det, "limit", 1.0)
            remaining = self._f64(det, "remaining", 0.0)
            used = max(limit - remaining, 0)
            pct = (used / limit * 100) if limit > 0 else 0
            reset = self._fmt_ts(det.get("resetTime"))
            rows.append({"label": f"5 小时窗口", "value": f"剩余 {remaining:.0f} / {limit:.0f}",
                         "unit": "", "emph": (i == 0)})
            rows.append({"label": "已用", "value": f"{pct:.1f}%", "unit": ""})
            if reset:
                rows.append({"label": "重置", "value": reset, "unit": ""})
        usage = data.get("usage")
        if isinstance(usage, dict):
            limit = self._f64(usage, "limit", 1.0)
            remaining = self._f64(usage, "remaining", 0.0)
            used = max(limit - remaining, 0)
            pct = (used / limit * 100) if limit > 0 else 0
            rows.append({"label": "周限额", "value": f"剩余 {remaining:.0f} / {limit:.0f}", "unit": ""})
            rows.append({"label": "已用", "value": f"{pct:.1f}%", "unit": ""})
            reset = self._fmt_ts(usage.get("resetTime"))
            if reset:
                rows.append({"label": "重置", "value": reset, "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到用量字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# 智谱 GLM Coding Plan（国内 / 国际 / 团队版）
#   GET {base}/api/monitor/usage/quota/limit   （Authorization 不加 Bearer）
#   团队版: ?type=2 + bigmodel-organization / bigmodel-project
#   data.limits[] 中 type=TOKENS_LIMIT: percentage(已用%), nextResetTime(毫秒), unit(3=5h/6=周)
# ---------------------------------------------------------------------------
@register("zhipu", "智谱 GLM Coding Plan", "智谱编程套餐（国内/国际/团队版）")
class ZhipuAdapter(ProviderAdapter):
    fields = [
        {"key": "region", "label": "版本", "type": "select", "required": True,
         "options": [
             {"value": "cn", "label": "国内 (open.bigmodel.cn)"},
             {"value": "intl", "label": "国际 (api.z.ai)"},
             {"value": "team", "label": "团队版 (open.bigmodel.cn)"},
         ], "default": "cn"},
        {"key": "api_key", "label": "API Key（不加 Bearer）", "type": "password", "required": True,
         "placeholder": "你的智谱 API Key"},
        {"key": "base_url", "label": "接口地址(可选, 默认按版本)", "type": "text", "required": False,
         "placeholder": "留空则按版本自动选择"},
        {"key": "org_id", "label": "组织 ID（团队版）", "type": "text", "required": False,
         "placeholder": "bigmodel-organization"},
        {"key": "project_id", "label": "项目 ID（团队版）", "type": "text", "required": False,
         "placeholder": "bigmodel-project"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        region = (cfg.get("region") or "cn").strip()
        override = (cfg.get("base_url") or "").rstrip("/")
        if override:
            base = override
            url = f"{base}/api/monitor/usage/quota/limit"
            if region == "team":
                url += "?type=2"
        elif region == "intl":
            base = "https://api.z.ai"
            url = f"{base}/api/monitor/usage/quota/limit"
        else:
            base = "https://open.bigmodel.cn"
            url = f"{base}/api/monitor/usage/quota/limit"
            if region == "team":
                url += "?type=2"
        headers = {
            "Authorization": api_key,  # 智谱用裸 key，不加 Bearer
            "Content-Type": "application/json",
            "Accept-Language": "en-US,en",
        }
        if region == "team":
            if cfg.get("org_id"):
                headers["bigmodel-organization"] = cfg["org_id"].strip()
            if cfg.get("project_id"):
                headers["bigmodel-project"] = cfg["project_id"].strip()
        status, raw = self._http("GET", url, headers=headers)
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if isinstance(data, dict) and data.get("success") is False:
            return {"ok": False, "error": f"API error: {data.get('msg', 'unknown')}"}
        d = data.get("data") if isinstance(data, dict) else None
        if d is None:
            return {"ok": False, "error": f"响应缺少 data 字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        rows = []
        level = d.get("level")
        if level:
            rows.append({"label": "套餐等级", "value": str(level), "unit": ""})
        # 显式 unit 分类（3=5h, 6=周），未分类条目按重置时间兜底填充
        five_hour = None
        weekly = None
        unclassified = []
        for lim in d.get("limits", []) or []:
            if not isinstance(lim, dict):
                continue
            if str(lim.get("type", "")).upper() != "TOKENS_LIMIT":
                continue
            pct = self._f64(lim, "percentage")
            reset = self._fmt_ts(lim.get("nextResetTime"))
            entry = (lim.get("nextResetTime"), pct, reset)
            unit = lim.get("unit")
            if unit == 3 and five_hour is None:
                five_hour = entry
            elif unit == 6 and weekly is None:
                weekly = entry
            else:
                unclassified.append(entry)
        unclassified.sort(key=lambda e: (e[0] is None, e[0] if e[0] is not None else float("-inf")))
        for entry in unclassified:
            if five_hour is None:
                five_hour = entry
            elif weekly is None:
                weekly = entry
        for name, slot in (("5 小时窗口", five_hour), ("周限额", weekly)):
            if slot is None:
                continue
            _, pct, reset = slot
            rows.append({"label": name, "value": f"已用 {pct:.1f}%", "unit": "", "emph": True})
            if reset:
                rows.append({"label": "重置", "value": reset, "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到 TOKENS_LIMIT 数据: {json.dumps(d, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# MiniMax Coding Plan（国内 / 国际）
#   GET {base}/v1/api/openplatform/coding_plan/remains
#   model_remains[].{model_name,current_interval_remaining_percent,end_time,
#                    current_weekly_status,current_weekly_remaining_percent,weekly_end_time}
#   utilization = 100 - remaining_percent；周桶仅 current_weekly_status==1
# ---------------------------------------------------------------------------
@register("minimax", "MiniMax Coding Plan", "MiniMax 编程套餐（remains 接口）")
class MiniMaxAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "eyJ..."},
        {"key": "base_url", "label": "接口地址", "type": "select", "required": True,
         "options": [
             {"value": "https://api.minimaxi.com", "label": "国内 (api.minimaxi.com)"},
             {"value": "https://api.minimax.io", "label": "国际 (api.minimax.io)"},
         ], "default": "https://api.minimaxi.com"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "https://api.minimaxi.com").rstrip("/")
        status, raw = self._http("GET", f"{base}/v1/api/openplatform/coding_plan/remains",
                                 headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        br = data.get("base_resp", {}) if isinstance(data, dict) else {}
        if isinstance(br, dict) and br.get("status_code") not in (0, None):
            return {"ok": False, "error": f"API error (code {br.get('status_code')}): {br.get('status_msg', '')}"}
        rows = []
        for mr in (data.get("model_remains", []) or []) if isinstance(data, dict) else []:
            if not isinstance(mr, dict) or mr.get("model_name") != "general":
                continue
            rem5 = self._f64(mr, "current_interval_remaining_percent", 0.0)
            used5 = 100 - rem5
            end5 = self._fmt_ts(mr.get("end_time"))
            rows.append({"label": "5 小时窗口", "value": f"剩余 {rem5:.1f}%", "unit": "", "emph": True})
            rows.append({"label": "已用", "value": f"{used5:.1f}%", "unit": ""})
            if end5:
                rows.append({"label": "重置", "value": end5, "unit": ""})
            if mr.get("current_weekly_status") == 1:
                remw = self._f64(mr, "current_weekly_remaining_percent", 0.0)
                usedw = 100 - remw
                endw = self._fmt_ts(mr.get("weekly_end_time"))
                rows.append({"label": "周限额", "value": f"剩余 {remw:.1f}%", "unit": ""})
                rows.append({"label": "已用", "value": f"{usedw:.1f}%", "unit": ""})
                if endw:
                    rows.append({"label": "重置", "value": endw, "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到 model_remains 数据: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# 商汤 Sensenova Coding Plan
#   GET https://platform.sensenova.cn/lite/console/v1/user/coding-plan/usages
#   Query: account_id + 可重复 model_ids
#   鉴权: Authorization: Bearer <JWT> + Referer https://platform.sensenova.cn/console
# ---------------------------------------------------------------------------
@register("sensenova", "商汤 Sensenova", "商汤 Coding Plan 用量（/lite/console/v1/user/coding-plan/usages）")
class SensenovaAdapter(ProviderAdapter):
    fields = [
        {"key": "access_token", "label": "OAuth Access Token (JWT)", "type": "password", "required": True,
         "placeholder": "eyJhbGciOi..."},
        {"key": "account_id", "label": "Account ID", "type": "text", "required": True,
         "placeholder": "019f4c8e-ace9-7072-a41f-c92b8120c28a"},
        {"key": "model_ids", "label": "模型 ID（逗号分隔，可多个）", "type": "text", "required": True,
         "placeholder": "sensenova-6.8-flash-lite,sensenova-u1-fast"},
        {"key": "base_url", "label": "接口地址(可选)", "type": "text", "required": False,
         "placeholder": "https://platform.sensenova.cn",
         "default": "https://platform.sensenova.cn"},
    ]

    def query(self, cfg):
        token = (cfg.get("access_token") or "").strip()
        account_id = (cfg.get("account_id") or "").strip()
        base = (cfg.get("base_url") or "https://platform.sensenova.cn").rstrip("/")
        if not token:
            return {"ok": False, "error": "缺少 access token"}
        if not account_id:
            return {"ok": False, "error": "缺少 account_id"}
        model_ids = [m.strip() for m in (cfg.get("model_ids") or "").split(",") if m.strip()]
        if not model_ids:
            return {"ok": False, "error": "缺少 model_ids"}
        params = [("account_id", account_id)]
        params += [("model_ids", m) for m in model_ids]
        url = f"{base}/lite/console/v1/user/coding-plan/usages?{urllib.parse.urlencode(params)}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN",
            "Referer": "https://platform.sensenova.cn/console",
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"),
        }
        status, raw = self._http("GET", url, headers=headers)
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)[:400]}"}
        if not isinstance(data, (dict, list)):
            return {"ok": False, "error": f"返回格式异常: {str(data)[:200]}"}

        # 实际返回结构: {"model_remaining_percent": {"<model>": 100, ...}}
        # 兼容其他可能的包装: data / result / usage 下的同名对象
        def find_remaining_map(node):
            if not isinstance(node, dict):
                return None
            for key in ("model_remaining_percent", "model_remaining", "remaining_percent"):
                v = node.get(key)
                if isinstance(v, dict) and v and all(isinstance(x, (int, float)) or
                                                     (isinstance(x, str) and x.replace(".", "", 1).replace("%", "", 1).isdigit())
                                                     for x in v.values()):
                    return v
            return None

        target = None
        if isinstance(data, dict):
            target = find_remaining_map(data)
            if target is None:
                for k in ("data", "result", "Result", "usage", "usages"):
                    v = data.get(k)
                    if isinstance(v, dict):
                        target = find_remaining_map(v)
                        if target is not None:
                            break

        if target is not None:
            rows = []
            for model, pct in target.items():
                try:
                    val = float(str(pct).replace("%", "").strip())
                except Exception:
                    val = None
                if val is not None:
                    rows.append({"label": f"{model} 剩余", "value": f"{val:.0f}%",
                                 "unit": "", "emph": (val < 30)})
            if rows:
                return {"ok": True, "rows": rows}

        # 兜底：递归展开 JSON，按关键字段排序展示
        flat = []

        def walk(node, prefix=""):
            if isinstance(node, dict):
                for k, v in node.items():
                    if isinstance(v, (dict, list)):
                        walk(v, f"{prefix}{k}.")
                    else:
                        flat.append((f"{prefix}{k}".strip("."), v))
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    if isinstance(v, (dict, list)):
                        walk(v, f"{prefix}[{i}].")
                    else:
                        flat.append((f"{prefix}[{i}]".strip("."), v))

        walk(data)
        keywords = ("remaining", "remain", "quota", "usage", "percent", "limit", "used",
                    "reset", "balance", "free", "plan")
        ordered = []
        rest = []
        for label, val in flat:
            if isinstance(val, (dict, list)):
                continue
            low = label.lower()
            if any(k in low for k in keywords):
                ordered.append((label, val))
            else:
                rest.append((label, val))
        ordered.sort(key=lambda x: (
            "remaining" in x[0].lower() or "remain" in x[0].lower() or "free" in x[0].lower(),
            "percent" in x[0].lower() or "usage" in x[0].lower(),
        ), reverse=True)
        rows = []
        for label, val in ordered[:24]:
            rows.append({"label": label, "value": str(val), "unit": "", "emph": False})
        for label, val in rest[:8]:
            rows.append({"label": label, "value": str(val), "unit": ""})
        if not rows:
            return {"ok": False, "error": f"无可用字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        rows[0]["emph"] = True
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# ZenMux
#   GET {base_url}
#   data.quota_5_hour / quota_7_day: {usage_percentage(小数), resets_at, used_value_usd, max_value_usd}
#   data.plan.tier + data.account_status
# ---------------------------------------------------------------------------
@register("zenmux", "ZenMux", "ZenMux 订阅（直接 GET base_url）")
class ZenMuxAdapter(ProviderAdapter):
    fields = [
        {"key": "base_url", "label": "接口地址", "type": "text", "required": True,
         "placeholder": "https://zenmux.example.com"},
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "缺少接口地址"}
        status, raw = self._http("GET", base,
                                 headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "返回格式异常"}
        if data.get("success") is not True:
            return {"ok": False, "error": f"API error: {data.get('message', 'unknown')}"}
        d = data.get("data")
        if not isinstance(d, dict):
            return {"ok": False, "error": "响应缺少 data 字段"}
        rows = []
        plan = d.get("plan", {})
        tier = plan.get("tier") if isinstance(plan, dict) else None
        acct = d.get("account_status")
        if tier or acct:
            rows.append({"label": "套餐", "value": f"{tier} ({acct})".replace("None", "").strip(" ()"), "unit": ""})
        for key, name in (("quota_5_hour", "5 小时窗口"), ("quota_7_day", "7 天限额")):
            q = d.get(key)
            if not isinstance(q, dict):
                continue
            pct = self._f64(q, "usage_percentage", 0.0) * 100
            rows.append({"label": name, "value": f"已用 {pct:.1f}%", "unit": "", "emph": True})
            used = self._f64(q, "used_value_usd", 0.0)
            mx = self._f64(q, "max_value_usd", 0.0)
            if mx:
                rows.append({"label": "已用金额", "value": f"{used:.2f} / {mx:.2f}", "unit": "USD"})
            if q.get("resets_at"):
                rows.append({"label": "重置", "value": str(q["resets_at"]), "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到 quota 字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# 火山方舟 Agent / Coding Plan
#   POST https://open.volcengineapi.com/?Action=GetAFPUsage&Region=..&Version=2024-01-01
#   火山签名 V4（AK/SK），先探 GetAFPUsage，空再 GetCodingPlanUsage
# ---------------------------------------------------------------------------
def _volc_sign(ak, sk, action, region, x_date):
    """火山引擎签名 V4。返回 (authorization, x_content_sha256)。"""
    short_date = x_date[:8]
    x_content_sha256 = hashlib.sha256(b"").hexdigest()

    def q(s):
        return urllib.parse.quote(s, safe="-_.~")

    canonical_query = "&".join([
        f"Action={q(action)}", f"Region={q(region)}", "Version=2024-01-01"])
    canonical_headers = (
        "host:open.volcengineapi.com\n"
        f"x-date:{x_date}\n"
        f"x-content-sha256:{x_content_sha256}\n"
        "content-type:application/json; charset=utf-8\n"
    )
    signed_headers = "host;x-date;x-content-sha256;content-type"
    canonical_request = (
        f"POST\n/\n{canonical_query}\n{canonical_headers}\n{signed_headers}\n{x_content_sha256}")
    credential_scope = f"{short_date}/{region}/ark/request"
    string_to_sign = (
        f"HMAC-SHA256\n{x_date}\n{credential_scope}\n"
        f"{hashlib.sha256(canonical_request.encode()).hexdigest()}")

    def h(key, msg):
        if isinstance(key, str):
            key = key.encode("utf-8")
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    k_date = h(sk, short_date)
    k_region = h(k_date, region)
    k_service = h(k_region, "ark")
    k_signing = h(k_service, "request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (f"HMAC-SHA256 Credential={ak}/{credential_scope}, "
                     f"SignedHeaders={signed_headers}, Signature={signature}")
    return authorization, x_content_sha256


@register("volcengine", "火山方舟 Agent/Coding Plan", "火山方舟套餐（AK/SK 签名 V4）")
class VolcengineAdapter(ProviderAdapter):
    fields = [
        {"key": "access_key_id", "label": "AccessKey ID", "type": "text", "required": True,
         "placeholder": "AKLT..."},
        {"key": "secret_access_key", "label": "Secret Access Key", "type": "password", "required": True,
         "placeholder": "SK..."},
        {"key": "region", "label": "区域(可选)", "type": "text", "required": False,
         "placeholder": "cn-beijing", "default": "cn-beijing"},
    ]

    def query(self, cfg):
        ak = (cfg.get("access_key_id") or "").strip()
        sk = (cfg.get("secret_access_key") or "").strip()
        region = (cfg.get("region") or "cn-beijing").strip()
        if not ak or not sk:
            return {"ok": False, "error": "缺少 AK/SK"}
        x_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

        def call(action):
            auth, sha = _volc_sign(ak, sk, action, region, x_date)
            qs = urllib.parse.urlencode(
                [("Action", action), ("Region", region), ("Version", "2024-01-01")])
            headers = {
                "X-Date": x_date,
                "X-Content-Sha256": sha,
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": auth,
            }
            status, raw = self._http("POST", f"https://open.volcengineapi.com/?{qs}",
                                     headers=headers, raw_body=b"")
            data = self._parse_resp(raw, status)
            return status, data

        # 先 AFP，再 Coding Plan
        last_err = None
        for action in ("GetAFPUsage", "GetCodingPlanUsage"):
            try:
                status, data = call(action)
            except Exception as e:
                last_err = str(e)
                continue
            if status >= 400:
                if isinstance(data, dict):
                    err = (data.get("ResponseMetadata", {}) or {}).get("Error", {}) or {}
                    msg = err.get("Message", data.get("Message", ""))
                    code = (err.get("Code") or "").lower()
                    if any(k in code for k in ("auth", "signature", "denied", "unauthorized",
                                               "forbidden", "credential", "token", "access")):
                        return {"ok": False, "error": f"鉴权失败 (HTTP {status}): {msg}"}
                    last_err = f"HTTP {status}: {msg}"
                else:
                    last_err = f"HTTP {status}: {str(data)[:200]}"
                continue
            if not isinstance(data, dict):
                last_err = "返回格式异常"
                continue
            err = (data.get("ResponseMetadata", {}) or {}).get("Error", {}) or {}
            if err:
                last_err = f"API error: {err.get('Code','')} {err.get('Message','')}"
                continue
            rows = self._parse_afp(data) if action == "GetAFPUsage" else self._parse_coding(data)
            if rows:
                return {"ok": True, "rows": rows}
        return {"ok": False, "error": last_err or "未找到套餐用量数据"}

    @staticmethod
    def _parse_afp(data):
        result = data.get("Result", data)
        if not isinstance(result, dict):
            return []
        rows = []
        plan_type = (result.get("PlanType") or "").strip()
        if plan_type:
            rows.append({"label": "套餐", "value": f"Agent Plan {plan_type}", "unit": ""})
        for key, name in (("AFPFiveHour", "5 小时窗口"), ("AFPWeekly", "周限额"),
                          ("AFPMonthly", "月限额")):
            w = result.get(key)
            if not isinstance(w, dict):
                continue
            quota = ProviderAdapter._f64(w, "Quota", 0.0)
            if quota <= 0:
                continue
            used = ProviderAdapter._f64(w, "Used", 0.0)
            pct = used / quota * 100
            rows.append({"label": name, "value": f"已用 {pct:.1f}%", "unit": "", "emph": True})
            rows.append({"label": "已用/额度", "value": f"{used:.0f} / {quota:.0f}", "unit": ""})
            reset = ProviderAdapter._fmt_ts(w.get("ResetTime"))
            if reset:
                rows.append({"label": "重置", "value": reset, "unit": ""})
        return rows

    @staticmethod
    def _parse_coding(data):
        result = data.get("Result", data)
        if not isinstance(result, dict):
            return []
        arr = result.get("QuotaUsage") or result.get("Usages") or result.get("Details") or []
        rows = []
        for item in arr if isinstance(arr, list) else []:
            if not isinstance(item, dict):
                continue
            level = str(item.get("Level") or item.get("Type") or item.get("Period")
                        or item.get("Label") or item.get("Window") or "").lower()
            if "session" in level or "5h" in level or "five" in level:
                name = "5 小时窗口"
            elif "week" in level or "7d" in level:
                name = "周限额"
            elif "month" in level:
                name = "月限额"
            else:
                continue
            pct = ProviderAdapter._f64(item, "Percent",
                            ProviderAdapter._f64(item, "UsedPercent", ProviderAdapter._f64(item, "UsagePercent", 0.0)))
            rows.append({"label": name, "value": f"已用 {pct:.1f}%", "unit": "", "emph": True})
            reset = ProviderAdapter._fmt_ts(item.get("ResetTimestamp") or item.get("ResetTime"))
            if reset:
                rows.append({"label": "重置", "value": reset, "unit": ""})
        return rows


# ===========================================================================
# 三、官方订阅（OAuth）
# ===========================================================================

# ---------------------------------------------------------------------------
# Claude 官方订阅
#   GET https://api.anthropic.com/api/oauth/usage
#   顶层键即窗口名，每个窗口 {utilization(已用%), resets_at}；extra_usage 单独处理
# ---------------------------------------------------------------------------
@register("claude_official", "Claude 官方订阅", "Anthropic 官方订阅额度（OAuth token）")
class ClaudeOfficialAdapter(ProviderAdapter):
    fields = [
        {"key": "access_token", "label": "OAuth Access Token", "type": "password", "required": True,
         "placeholder": "粘贴 claude.ai 的 OAuth token"},
    ]

    def query(self, cfg):
        token = (cfg.get("access_token") or "").strip()
        if not token:
            return {"ok": False, "error": "缺少 access token"}
        status, raw = self._http("GET", "https://api.anthropic.com/api/oauth/usage",
                                 headers={"Authorization": f"Bearer {token}",
                                          "anthropic-beta": "oauth-2025-04-20",
                                          "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "返回格式异常"}
        rows = []
        for key, val in data.items():
            if key == "extra_usage":
                if isinstance(val, dict):
                    if val.get("is_enabled"):
                        rows.append({"label": "额外用量", "value": f"{val.get('used_credits', '-')} / {val.get('monthly_limit', '-')}",
                                     "unit": "credits", "emph": True})
                continue
            if isinstance(val, dict) and "utilization" in val:
                pct = self._f64(val, "utilization", 0.0)
                remaining = max(100 - pct, 0)
                rows.append({"label": key, "value": f"剩余 {remaining:.1f}%", "unit": "", "emph": True})
                rows.append({"label": "已用", "value": f"{pct:.1f}%", "unit": ""})
                if val.get("resets_at"):
                    rows.append({"label": "重置", "value": str(val["resets_at"]), "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到用量字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# Codex / ChatGPT 订阅
#   GET https://chatgpt.com/backend-api/wham/usage
#   rate_limit.{primary,secondary}_window.{used_percent,limit_window_seconds,reset_at}
# ---------------------------------------------------------------------------
@register("codex_official", "Codex / ChatGPT 订阅", "OpenAI Codex 订阅额度（OAuth token）")
class CodexOfficialAdapter(ProviderAdapter):
    fields = [
        {"key": "access_token", "label": "OAuth Access Token", "type": "password", "required": True,
         "placeholder": "粘贴 ChatGPT 的 access token"},
        {"key": "account_id", "label": "Account ID (可选)", "type": "text", "required": False,
         "placeholder": "ChatGPT-Account-Id 请求头"},
    ]

    def query(self, cfg):
        token = (cfg.get("access_token") or "").strip()
        if not token:
            return {"ok": False, "error": "缺少 access token"}
        headers = {"Authorization": f"Bearer {token}", "User-Agent": "codex-cli", "Accept": "application/json"}
        if cfg.get("account_id"):
            headers["ChatGPT-Account-Id"] = cfg["account_id"].strip()
        status, raw = self._http("GET", "https://chatgpt.com/backend-api/wham/usage", headers=headers)
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        rl = data.get("rate_limit", {}) if isinstance(data, dict) else {}
        if not isinstance(rl, dict):
            return {"ok": False, "error": "响应缺少 rate_limit 字段"}

        def tier_name(seconds):
            seconds = int(seconds or 0)
            if seconds == 18000:
                return "5 小时窗口"
            if seconds == 604800:
                return "7 天限额"
            if seconds == 2592000:
                return "30 天限额"
            if seconds >= 86400:
                return f"{seconds // 86400} 天限额"
            return f"{seconds // 3600} 小时窗口"

        rows = []
        for key, name in (("primary_window", None), ("secondary_window", None)):
            w = rl.get(key)
            if not isinstance(w, dict):
                continue
            label = name or tier_name(w.get("limit_window_seconds"))
            pct = self._f64(w, "used_percent", 0.0)
            remaining = max(100 - pct, 0)
            reset = self._fmt_ts(w.get("reset_at"))
            rows.append({"label": label, "value": f"剩余 {remaining:.1f}%", "unit": "", "emph": True})
            rows.append({"label": "已用", "value": f"{pct:.1f}%", "unit": ""})
            if reset:
                rows.append({"label": "重置", "value": reset, "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到 rate_limit 窗口: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# Gemini CLI 订阅（两步：loadCodeAssist -> retrieveUserQuota）
#   buckets[].{remainingFraction(0-1), resetTime, modelId}，每类取最小 remaining
# ---------------------------------------------------------------------------
@register("gemini_official", "Gemini CLI 订阅", "Gemini CLI 订阅额度（OAuth token）")
class GeminiOfficialAdapter(ProviderAdapter):
    fields = [
        {"key": "access_token", "label": "OAuth Access Token", "type": "password", "required": True,
         "placeholder": "粘贴 Gemini 的 OAuth token"},
    ]

    def query(self, cfg):
        token = (cfg.get("access_token") or "").strip()
        if not token:
            return {"ok": False, "error": "缺少 access token"}
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        # Step 1: loadCodeAssist
        try:
            s1, raw1 = self._http("POST", "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
                                  headers=headers,
                                  body={"metadata": {"ideType": "GEMINI_CLI", "pluginType": "GEMINI"}})
            d1 = self._parse_resp(raw1, s1)
        except Exception as e:
            return {"ok": False, "error": f"loadCodeAssist 失败: {e}"}
        if s1 >= 400:
            return {"ok": False, "error": f"loadCodeAssist HTTP {s1}: {json.dumps(d1, ensure_ascii=False)[:300]}"}
        project = None
        if isinstance(d1, dict):
            p = d1.get("cloudaicompanionProject")
            if isinstance(p, dict):
                project = p.get("id") or p.get("projectId")
            elif isinstance(p, str):
                project = p
        # Step 2: retrieveUserQuota
        body = {"project": project} if project else {}
        try:
            s2, raw2 = self._http("POST", "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota",
                                  headers=headers, body=body)
            d2 = self._parse_resp(raw2, s2)
        except Exception as e:
            return {"ok": False, "error": f"retrieveUserQuota 失败: {e}"}
        if s2 >= 400:
            return {"ok": False, "error": f"retrieveUserQuota HTTP {s2}: {json.dumps(d2, ensure_ascii=False)[:300]}"}
        buckets = d2.get("buckets", []) if isinstance(d2, dict) else []
        if not buckets:
            return {"ok": False, "error": f"响应缺少 buckets: {json.dumps(d2, ensure_ascii=False)[:300]}"}
        # 按 modelId 分类，每类取最小 remainingFraction
        cats = {}
        for b in buckets:
            if not isinstance(b, dict):
                continue
            mid = str(b.get("modelId", ""))
            if "flash-lite" in mid:
                cat = "Gemini Flash Lite"
            elif "flash" in mid:
                cat = "Gemini Flash"
            elif "pro" in mid:
                cat = "Gemini Pro"
            else:
                cat = mid or "其他"
            rem = max(0.0, min(1.0, self._f64(b, "remainingFraction", 1.0)))
            if cat not in cats or rem < cats[cat][0]:
                cats[cat] = (rem, b.get("resetTime"))
        rows = []
        order = ["Gemini Pro", "Gemini Flash", "Gemini Flash Lite"]
        sorted_cats = sorted(cats.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99)
        for cat, (rem, reset) in sorted_cats:
            used = (1 - rem) * 100
            rows.append({"label": cat, "value": f"剩余 {rem * 100:.1f}%", "unit": "", "emph": True})
            rows.append({"label": "已用", "value": f"{used:.1f}%", "unit": ""})
            if reset:
                rows.append({"label": "重置", "value": str(reset), "unit": ""})
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# Grok Build 订阅（gRPC-web，protobuf 启发式解析）
#   POST https://grok.com/grok_api_v2.GrokBuildBilling/GetGrokCreditsConfig
#   请求体: 5 字节空帧 [0x00,0x00,0x00,0x00,0x00]
#   响应: gRPC-web 帧 -> 递归扫描 protobuf
#     已用%: float 字段 path.last()==1 且 [0,100]，取最浅最早
#     重置:  varint 在 [1.7e9, 2.1e9] 且 > now，优先 path [1,5,1]
# ---------------------------------------------------------------------------
def _scan_protobuf(data, path=(), depth=0, out=None):
    """递归扫描 protobuf 字段。out: [(type, path, value)]，type in (varint, float, str)。"""
    if out is None:
        out = []
    if depth > 4 or not data:
        return out
    i = 0
    n = len(data)
    while i < n:
        # 读取 tag（varint）
        tag = 0
        shift = 0
        while i < n:
            b = data[i]
            tag |= (b & 0x7f) << shift
            i += 1
            if not (b & 0x80):
                break
            shift += 7
            if shift > 35:
                return out
        field = tag >> 3
        wire = tag & 7
        if field == 0:
            break
        if wire == 0:  # varint
            val = 0
            shift = 0
            while i < n:
                b = data[i]
                val |= (b & 0x7f) << shift
                i += 1
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 70:
                    val = -1
                    break
            out.append(("varint", path + (field,), val))
        elif wire == 1:  # 64-bit
            i += 8
        elif wire == 2:  # length-delimited
            ln = 0
            shift = 0
            while i < n:
                b = data[i]
                ln |= (b & 0x7f) << shift
                i += 1
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 35:
                    ln = -1
                    break
            if ln < 0:
                break
            chunk = data[i:i + ln]
            # 尝试解析为字符串（可读）
            try:
                if chunk and all(32 <= c < 127 for c in chunk):
                    out.append(("str", path + (field,), chunk.decode()))
            except Exception:
                pass
            _scan_protobuf(chunk, path + (field,), depth + 1, out)
            i += ln
        elif wire == 5:  # 32-bit float
            if i + 4 <= n:
                val = struct.unpack("<f", data[i:i + 4])[0]
                out.append(("float", path + (field,), val))
            i += 4
        else:
            break
    return out


def _parse_grpcweb(data):
    """解析 gRPC-web 响应，返回 (payloads_bytes, grpc_status, grpc_message)。"""
    payloads = []
    status = None
    msg = None
    i = 0
    while i + 5 <= len(data):
        flags = data[i]
        length = int.from_bytes(data[i + 1:i + 5], "big")
        chunk = data[i + 5:i + 5 + length]
        i += 5 + length
        if flags & 0x80:  # trailer
            try:
                text = chunk.decode("utf-8", "replace")
                m = re.search(r"grpc-status:\s*(\d+)", text)
                if m:
                    status = int(m.group(1))
                m = re.search(r"grpc-message:\s*(.+)", text)
                if m:
                    msg = urllib.parse.unquote(m.group(1).strip())
            except Exception:
                pass
        else:
            payloads.append(chunk)
    return b"".join(payloads), status, msg


@register("grok_build", "Grok Build 订阅", "xAI Grok Build 订阅额度（gRPC-web）")
class GrokBuildAdapter(ProviderAdapter):
    fields = [
        {"key": "access_token", "label": "OAuth Access Token", "type": "password", "required": True,
         "placeholder": "粘贴 Grok 的 access token"},
    ]

    def query(self, cfg):
        token = (cfg.get("access_token") or "").strip()
        if not token:
            return {"ok": False, "error": "缺少 access token"}
        headers = {
            "Authorization": f"Bearer {token}",
            "Origin": "https://grok.com",
            "Referer": "https://grok.com/?_s=usage",
            "Accept": "*/*",
            "Content-Type": "application/grpc-web+proto",
            "x-grpc-web": "1",
            "x-user-agent": "connect-es/2.1.1",
            "User-Agent": "cc-switch",
        }
        try:
            status, raw = self._http("POST", "https://grok.com/grok_api_v2.GrokBuildBilling/GetGrokCreditsConfig",
                                     headers=headers, raw_body=b"\x00\x00\x00\x00\x00")
        except Exception as e:
            return {"ok": False, "error": f"请求失败: {e}"}
        if status == 408:
            return {"ok": False, "error": "请求超时，请重试"}
        if not isinstance(raw, bytes):
            return {"ok": False, "error": f"HTTP {status}: {str(raw)[:200]}"}
        payload, gstatus, gmsg = _parse_grpcweb(raw)
        if gstatus is not None and gstatus != 0:
            low = (gmsg or "").lower()
            if gstatus == 16 or (gstatus == 7 and ("credentials" in low or "unauthenticated" in low or "invalid" in low)):
                return {"ok": False, "error": f"鉴权失败: {gmsg or f'gRPC {gstatus}'}"}
            return {"ok": False, "error": f"gRPC error {gstatus}: {gmsg or ''}"}

        items = _scan_protobuf(payload)
        floats = [(p, v) for t, p, v in items if t == "float"]
        varints = [(p, v) for t, p, v in items if t == "varint"]
        strs = [(p, v) for t, p, v in items if t == "str"]

        # 已用百分比：float path.last()==1 且 [0,100]，取 (len(path), 顺序) 最小
        pct = None
        pct_cands = [(p, v) for p, v in floats if p and p[-1] == 1 and 0 <= v <= 100]
        if pct_cands:
            pct_cands.sort(key=lambda x: (len(x[0]), floats.index((x[0], x[1]))))
            pct = pct_cands[0][1]
        elif not floats:
            # proto3 省略 0 值字段：有重置时间 + 用量周期标记 -> 按 0%
            now = datetime.datetime.now(datetime.timezone.utc).timestamp()
            has_reset = any(1.7e9 <= v <= 2.1e9 and v > now for _, v in varints)
            has_period = any(p[0] == 1 and len(p) >= 2 and p[1] == 6 for p, v in varints) or \
                         any(p == (1, 8, 1) and v in (1, 2) for p, v in varints)
            if has_reset and has_period:
                pct = 0.0

        # 重置时间：varint 在 [1.7e9, 2.1e9] 且 > now
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        resets = [(p, v) for p, v in varints if 1.7e9 <= v <= 2.1e9 and v > now]
        reset = None
        exact = [(p, v) for p, v in resets if p == (1, 5, 1)]
        if exact:
            reset = min(exact, key=lambda x: x[1])[1]
        elif resets:
            reset = min(resets, key=lambda x: x[1])[1]

        if pct is None:
            return {"ok": False, "error": "无法解析 Grok 用量（protobuf 启发式解析失败）"}
        remaining = max(100 - pct, 0)
        rows = [{"label": "已用", "value": f"{pct:.1f}%", "unit": "", "emph": True},
                {"label": "剩余", "value": f"{remaining:.1f}%", "unit": ""}]
        # 窗口名按重置距离推断
        if reset:
            days = (reset - now) / 86400
            if 4 <= days <= 12:
                name = "周限额"
            elif 20 <= days <= 45:
                name = "月限额"
            else:
                name = "额度"
            rows[0]["label"] = name
            rows.append({"label": "重置", "value": self._fmt_ts(reset), "unit": ""})
        if strs:
            joined = " · ".join(dict.fromkeys(s for _, _, s in strs))[:80]
            if joined:
                rows.append({"label": "附加信息", "value": joined, "unit": ""})
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# OpenCode Go 订阅（OpenCode Go 套餐额度）
#   GET https://opencode.ai/zen/go/v1/usage
#   鉴权: Authorization: Bearer {api_key}（Anthropic 兼容 API Key，即 GO key）
#   响应 usage.{rolling,weekly,monthly}.{percent, resetsAt}
#   （兼容 usagePercent / resetInSec 等历史字段名）
# ---------------------------------------------------------------------------
@register("opencode_go", "OpenCode Go 订阅", "OpenCode Go 套餐额度（滚动/周/月百分比）")
class OpencodeGoAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "粘贴 OpenCode Go 的 API Key"},
        {"key": "base_url", "label": "站点地址 (可选)", "type": "text", "required": False,
         "placeholder": "https://opencode.ai"},
    ]

    def query(self, cfg):
        token = (cfg.get("api_key") or "").strip()
        if not token:
            return {"ok": False, "error": "缺少 API Key"}
        base = (cfg.get("base_url") or "https://opencode.ai").strip().rstrip("/")
        status, raw = self._http("GET", f"{base}/zen/go/v1/usage",
                                 headers={"Authorization": f"Bearer {token}",
                                          "User-Agent": "cc-switch",
                                          "Accept": "application/json"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "返回格式异常"}
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else data
        if not isinstance(usage, dict):
            return {"ok": False, "error": "响应缺少 usage 字段"}

        def window_name(key):
            return {"rolling": "滚动 5h", "weekly": "本周", "monthly": "本月"}.get(key, key)

        rows = []
        for key, w in usage.items():
            if not isinstance(w, dict):
                continue
            pct = None
            for k in ("percent", "usagePercent", "usedPercent"):
                if k in w and w[k] is not None:
                    try:
                        pct = float(w[k])
                        break
                    except Exception:
                        continue
            if pct is None:
                continue
            remaining = max(100 - pct, 0)
            rows.append({"label": window_name(key), "value": f"剩余 {remaining:.1f}%", "unit": "",
                         "emph": True})
            rows.append({"label": "已用", "value": f"{pct:.1f}%", "unit": ""})
            reset = None
            if w.get("resetsAt"):
                reset = w["resetsAt"]
            elif "resetInSec" in w or "resetInSeconds" in w:
                reset = self._fmt_ts(w.get("resetInSec") or w.get("resetInSeconds"))
            if reset:
                rows.append({"label": "重置", "value": str(reset), "unit": ""})
            if w.get("status") and str(w["status"]) != "ok":
                rows.append({"label": "状态", "value": str(w["status"]), "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到用量窗口: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# GitHub Copilot
#   GET https://api.github.com/copilot_internal/user
#   鉴权: Authorization: token {github_token}（注意前缀是 token 不是 Bearer）
#   quota_snapshots.premium_interactions.{entitlement,remaining}
# ---------------------------------------------------------------------------
@register("github_copilot", "GitHub Copilot", "GitHub Copilot 订阅额度")
class GithubCopilotAdapter(ProviderAdapter):
    fields = [
        {"key": "github_token", "label": "GitHub Token", "type": "password", "required": True,
         "placeholder": "ghp_... 或 gho_..."},
        {"key": "api_base", "label": "API 地址(可选)", "type": "text", "required": False,
         "placeholder": "https://api.github.com", "default": "https://api.github.com"},
    ]

    def query(self, cfg):
        token = (cfg.get("github_token") or "").strip()
        base = (cfg.get("api_base") or "https://api.github.com").rstrip("/")
        if not token:
            return {"ok": False, "error": "缺少 GitHub token"}
        headers = {
            "Authorization": f"token {token}",  # Copilot 用 token 前缀
            "Content-Type": "application/json",
            "editor-version": "vscode/1.110.1",
            "editor-plugin-version": "copilot-chat/0.38.2",
            "user-agent": "GitHubCopilotChat/0.38.2",
            "x-github-api-version": "2025-10-01",
        }
        status, raw = self._http("GET", f"{base}/copilot_internal/user", headers=headers)
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "返回格式异常"}
        rows = []
        plan = data.get("copilot_plan")
        if plan:
            rows.append({"label": "套餐", "value": str(plan), "unit": ""})
        reset_date = data.get("quota_reset_date")
        snap = data.get("quota_snapshots", {}) or {}
        pi = snap.get("premium_interactions") if isinstance(snap, dict) else None
        if isinstance(pi, dict):
            entitlement = self._f64(pi, "entitlement")
            remaining = self._f64(pi, "remaining")
            used = max(entitlement - remaining, 0)
            if pi.get("unlimited"):
                rows.append({"label": "Premium 交互", "value": "无限量", "unit": "", "emph": True})
            else:
                rows.append({"label": "Premium 剩余", "value": f"{remaining:.0f} / {entitlement:.0f}",
                             "unit": "requests", "emph": True})
                rows.append({"label": "已用", "value": f"{used:.0f}", "unit": "requests"})
            if reset_date:
                rows.append({"label": "重置日期", "value": str(reset_date), "unit": ""})
        if not rows:
            return {"ok": False, "error": f"未找到 quota_snapshots 字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        return {"ok": True, "rows": rows}


# ===========================================================================
# 四、网关类
# ===========================================================================

# ---------------------------------------------------------------------------
# NewAPI / one-api
#   GET {base}/api/user/self
#   data.quota / used_quota（除以 divisor 得到金额），data.group 分组
#   admin 可用 New-Api-User 头查指定用户
# ---------------------------------------------------------------------------
@register("newapi", "NewAPI / one-api", "NewAPI、one-api 及各开源网关额度（/api/user/self）")
class NewAPIAdapter(ProviderAdapter):
    fields = [
        {"key": "base_url", "label": "站点地址", "type": "text", "required": True,
         "placeholder": "https://your-newapi.example.com"},
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
        {"key": "user_id", "label": "查询指定用户 ID (可选, 管理员)", "type": "text", "required": False,
         "placeholder": "填了会带 New-Api-User 头"},
        {"key": "divisor", "label": "额度换算除数（1 单位额度 ÷ 此数 = 金额）", "type": "number",
         "required": False, "placeholder": "500000", "default": "500000"},
        {"key": "currency", "label": "币种符号", "type": "text", "required": False,
         "placeholder": "$", "default": "$"},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "").rstrip("/")
        try:
            divisor = float(cfg.get("divisor") or 500000)
        except Exception:
            divisor = 500000.0
        currency = (cfg.get("currency") or "$").strip() or "$"
        if not base:
            return {"ok": False, "error": "缺少站点地址"}
        headers = {"Authorization": f"Bearer {api_key}"}
        if cfg.get("user_id"):
            headers["New-Api-User"] = cfg["user_id"].strip()
        status, raw = self._http("GET", f"{base}/api/user/self", headers=headers)
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)}"}
        d = data.get("data", data) if isinstance(data, dict) else {}
        if "quota" not in d and isinstance(data, dict) and data.get("success") is False:
            return {"ok": False, "error": f"API error: {data.get('message', data.get('error', 'unknown'))}"}
        if "quota" not in d:
            return {"ok": False, "error": f"响应中未找到 quota 字段: {json.dumps(data, ensure_ascii=False)[:300]}"}
        quota = self._f64(d, "quota")
        used_quota = self._f64(d, "used_quota")
        balance = quota / divisor if divisor else 0.0
        total = (quota + used_quota) / divisor if divisor else 0.0
        group = d.get("group") or "默认方案"
        rows = [{"label": "分组", "value": str(group), "unit": "", "emph": False}]
        rows.append({"label": "剩余额度", "value": f"{balance:.2f}", "unit": currency, "emph": True})
        if used_quota:
            rows.append({"label": "已用", "value": f"{used_quota / divisor:.2f}", "unit": currency})
            rows.append({"label": "总额度", "value": f"{total:.2f}", "unit": currency})
        if d.get("username"):
            rows.append({"label": "账户", "value": str(d["username"]), "unit": ""})
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# OpenAI 风格计费
#   GET {base}/v1/dashboard/billing/subscription + /usage
# ---------------------------------------------------------------------------
@register("openai_billing", "OpenAI 风格计费", "适用于支持 /v1/dashboard/billing/* 的中转与 TokenPlan 服务")
class OpenAIBillingAdapter(ProviderAdapter):
    fields = [
        {"key": "base_url", "label": "站点地址", "type": "text", "required": True,
         "placeholder": "https://your-gateway.example.com"},
        {"key": "api_key", "label": "API Key", "type": "password", "required": True,
         "placeholder": "sk-..."},
    ]

    def query(self, cfg):
        api_key = (cfg.get("api_key") or "").strip()
        base = (cfg.get("base_url") or "").rstrip("/")
        if not base:
            return {"ok": False, "error": "缺少站点地址"}
        hdrs = {"Authorization": f"Bearer {api_key}"}
        rows = []
        total = 0.0
        try:
            s1, raw1 = self._http("GET", f"{base}/v1/dashboard/billing/subscription", headers=hdrs)
            sub = self._parse_resp(raw1, s1)
            if s1 < 400 and isinstance(sub, dict):
                total = self._f64(sub, "total_granted", 0.0)
                hard = self._f64(sub, "hard_limit_usd", 0.0)
                if total:
                    rows.append({"label": "总额度", "value": f"{total:.2f}", "unit": "USD", "emph": True})
                if hard:
                    rows.append({"label": "硬性上限", "value": f"{hard:.2f}", "unit": "USD"})
        except Exception:
            pass
        try:
            s2, raw2 = self._http("GET", f"{base}/v1/dashboard/billing/usage", headers=hdrs)
            use = self._parse_resp(raw2, s2)
            if s2 < 400 and isinstance(use, dict):
                total_usage = self._f64(use, "total_usage", 0.0) / 100.0  # 单位是美分
                rows.append({"label": "已用", "value": f"{total_usage:.2f}", "unit": "USD"})
                if total:
                    rem = max(total - total_usage, 0)
                    rows.append({"label": "剩余", "value": f"{rem:.2f}", "unit": "USD", "emph": True})
        except Exception:
            pass
        if not rows:
            return {"ok": False, "error": "接口均未返回有效数据"}
        return {"ok": True, "rows": rows}


# ---------------------------------------------------------------------------
# 通用自定义 HTTP
# ---------------------------------------------------------------------------
def _dig(data, path):
    """按 a.b[0].c 这类路径从 dict/list 取值。"""
    if path is None:
        return None
    parts = []
    for m in re.finditer(r"([^.\[\]]+)|\[(\d+)\]", path):
        if m.group(1):
            parts.append(("k", m.group(1)))
        else:
            parts.append(("i", int(m.group(2))))
    cur = data
    for kind, val in parts:
        if isinstance(cur, dict) and kind == "k":
            cur = cur.get(val)
        elif isinstance(cur, list) and kind == "i" and val < len(cur):
            cur = cur[val]
        else:
            return None
    return cur


@register("custom_http", "自定义 HTTP", "通用适配器，配置请求与字段 JSON 路径即可，无需写代码")
class CustomHTTPAdapter(ProviderAdapter):
    fields = [
        {"key": "method", "label": "请求方法", "type": "select", "required": True,
         "options": ["GET", "POST"]},
        {"key": "url", "label": "请求地址", "type": "text", "required": True,
         "placeholder": "https://example.com/api/balance"},
        {"key": "headers", "label": "额外请求头 (JSON)", "type": "text", "required": False,
         "placeholder": '{"X-Api-Key": "xxx"}'},
        {"key": "body", "label": "请求体 (JSON，POST 时)", "type": "text", "required": False,
         "placeholder": '{"key": "xxx"}'},
        {"key": "path_amount", "label": "余额字段路径", "type": "text", "required": False,
         "placeholder": "data.balance"},
        {"key": "path_used", "label": "已用字段路径", "type": "text", "required": False,
         "placeholder": "data.used"},
        {"key": "unit", "label": "币种/单位", "type": "text", "required": False, "placeholder": "$"},
    ]

    def query(self, cfg):
        method = (cfg.get("method") or "GET").upper()
        url = (cfg.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "缺少请求地址"}
        headers = {"Authorization": f"Bearer {cfg.get('api_key','').strip()}"}
        try:
            extra = json.loads(cfg.get("headers") or "{}")
            if isinstance(extra, dict):
                headers.update(extra)
        except Exception:
            pass
        body = None
        if method == "POST":
            try:
                body = json.loads(cfg.get("body") or "{}")
            except Exception:
                body = None
        try:
            status, raw = self._http(method, url, headers=headers, body=body)
            data = self._parse_resp(raw, status)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {json.dumps(data, ensure_ascii=False)[:300]}"}
        unit = (cfg.get("unit") or "").strip()
        rows = []
        for label, path, emph in (("余额", "path_amount", True), ("已用", "path_used", False)):
            p = (cfg.get(path) or "").strip()
            if p:
                v = _dig(data, p)
                rows.append({"label": label, "value": "-" if v is None else str(v), "unit": unit, "emph": emph})
        if not rows:
            rows.append({"label": "原始响应", "value": json.dumps(data, ensure_ascii=False)[:300], "unit": ""})
        return {"ok": True, "rows": rows}


# ===========================================================================
# 在这里新增你的自定义提供商！方式：
#   1. 定义类继承 ProviderAdapter，实现 query(self, cfg)
#   2. 用 @register("你的类型id", "显示名称", "说明") 装饰
#   3. 重启服务，前端即可选择
# 示例：
# @register("my_provider", "我的服务商", "这是示例")
# class MyProviderAdapter(ProviderAdapter):
#     fields = [{"key": "api_key", "label": "API Key", "type": "password", "required": True}]
#     def query(self, cfg):
#         # 在这里调用你自己的查询逻辑，返回 {"ok": True, "rows": [...]}
#         return {"ok": True, "rows": [{"label": "示例", "value": "123", "unit": "$", "emph": True}]}
# ===========================================================================
