# AI 用量查询

一个本地运行的网页工具，用来一站式查看你各个 AI 服务商的**余额 / TokenPlan 用量**。
内置支持 **Deepseek**、**NewAPI / one-api**、**OpenAI 风格计费** 以及 **通用自定义 HTTP**，
并且可以**在代码里自定义查询方式**，添加任意服务商。

## 特性

- 🎯 **多服务商支持**：Deepseek、商汤、NewAPI/one-api、OpenAI 风格计费、自定义 HTTP 等 19 种适配器
- 🧩 **代码可扩展**：在 `providers.py` 里新增一个类即可接入任意服务商
- ⟳ **独立刷新按钮**：可刷新单个或一键刷新全部（刷新替换旧数据，不会累积）
- 🔄 **打开页面自动刷新**：每次打开网页自动查询所有配置
- 🌗 **深浅色主题智能切换**：跟随系统 `prefers-color-scheme` 自动切换
- ✨ **粒子效果**：背景粒子层不遮挡卡片，可点击交互不受影响
- 📐 **堆积卡片布局**：每张卡片独立高度，不拉伸对齐
- 🏷️ **显示名称自动填充**：添加提供商时默认填入适配器名称
- 📈 **用量统计 Dashboard**：请求量 / token / 成本趋势、请求日志、按提供商/模型统计、缓存命中率
- 🚦 **本地用量代理**：把 AI 工具指向本地代理即可自动记录每次请求的 token 与成本
- 🌐 **全局用量（会话日志导入）**：无需配置提供商，自动扫描本机 Claude Code / Codex / Gemini / OpenCode 会话日志
- 🛡️ **防重复启动**：重复运行 `server.py` 会自动检测并取消，避免端口冲突
- 📦 **可打包为 exe**：用 PyInstaller 一条命令打包成单文件 exe
- 🔒 **本地运行、密钥本地存储**：数据只保存在本机 `config.json`，不上传任何服务器
- 🚫 **零依赖**：仅用 Python 标准库，无需 pip 安装

## 截图展示

![4aa767a5fadcdd7adbc1dd5cf888f043](E:\WZLN\技术_项目\A项目_程序\0纯ai制作\ai用量查询\pictures\4aa767a5fadcdd7adbc1dd5cf888f043.png)

![9042497b2155b8c06d27eaeed69e0d97](pictures\9042497b2155b8c06d27eaeed69e0d97.png)

![image-20260811144138461](pictures\image-20260811144138461.png)

![image-20260811144314623](pictures\image-20260811144314623.png)

![ScreenShot_2026-08-11_144343_202](pictures\ScreenShot_2026-08-11_144343_202.png)

![ScreenShot_2026-08-11_144416_015](pictures\ScreenShot_2026-08-11_144416_015.png)

## 快速开始

需要本机已安装 Python 3（任意版本均可）。

```bash
# 在项目目录下启动
python server.py

# 或启动releases里的exe文件（会在程序运行目录创建json和db数据文件 请在合适的位置启动）
```

然后浏览器打开： **http://127.0.0.1:8123**

> 首次打开会显示"添加提供商"，添加后自动开始查询。
> 若服务已在运行，再次启动会提示"服务已在运行"并自动退出（防重复启动）。

## 使用说明

1. 点击右上角 **＋ 添加提供商**
2. 选择提供商类型（Deepseek / NewAPI / OpenAI 风格计费 / 自定义 HTTP）
3. 填写名称、API Key、站点地址等字段，点击保存
4. 卡片会自动查询并展示余额 / 用量
5. 每个卡片右上角有独立的 **⟳ 刷新** 按钮，顶部有 **⟳ 刷新全部** 按钮

**删除/编辑**：鼠标移到卡片，点右上角的 ✎（编辑）或 ✕（删除）。

## 用量统计 Dashboard（Usage & Cost Tracking）

页面顶部有两个页签：**📊 用量查询**（余额/套餐卡片）和 **📈 用量统计**（Dashboard）。

Dashboard 展示：
- **总览卡**：真实消耗 Tokens（fresh 输入+输出+缓存）、总成本、请求数、缓存命中率
- **趋势面积图**：输入/输出/缓存读写 token 与成本随时间变化（近 24h 按小时、更长按天）
- **请求日志表**：时间、来源、模型、输入/输出/缓存、成本、状态码，带分页
- **按提供商统计** / **按模型统计**：请求量、tokens、成本、成功率
- **定价管理**：内置 40+ 常见模型单价（每百万 token 美元），可增删改

统计数据的两个来源：

### 1. 本地用量代理（拦截并记录）
把你 AI 工具的 base_url 指向本服务的代理入口，所有请求会先经过代理、记录 token/成本后转发到真实上游：

```
base_url = http://127.0.0.1:8123/proxy/<providerId>
```

- 要求该提供商已在"用量查询"里配置（含 `base_url` + `api_key`）
- 支持 OpenAI（/v1/chat/completions、/v1/responses）、Anthropic（/v1/messages）、Gemini 协议
- 支持流式响应（SSE 事件聚合 usage）
- 例如 Claude Code：把 `ANTHROPIC_BASE_URL` 设为 `http://127.0.0.1:8123/proxy/3`

### 2. 全局用量（会话日志导入，无需配置提供商）
服务启动后自动扫描本机 CLI 的会话日志并导入，显示为 `Claude (Session)` / `Codex (Session)` / `Gemini (Session)`：

| 工具 | 扫描路径 |
|------|---------|
| Claude Code | `~/.claude/projects/**/*.jsonl` |
| Codex | `~/.codex/sessions/**/*.jsonl` 与 `~/.codex/archived_sessions/` |
| Gemini CLI | `~/.gemini/tmp/*/chats/session-*.json` |
| OpenCode | `~/.local/share/opencode/opencode.db`（SQLite） |

显示为 `Claude (Session)` / `Codex (Session)` / `Gemini (Session)` / `OpenCode (Session)`。
- 支持增量同步（记录文件 mtime + 行号），服务每 60 秒自动同步
- 也可以点 Dashboard 上的 **🔄 同步会话日志** 手动触发
- 代理记录与会话日志通过 request_id + token 指纹去重，避免双算
- 未定价的模型成本显示 $0，可在"定价管理"里补充后自动回填

### 成本计算
`成本 = Σ(token 桶 × 每百万单价 / 1e6) × cost_multiplier`；codex/gemini 的输入已含缓存读写，计价前扣除。

## 已内置适配器（对齐 cc-switch 用量查询能力）

### 余额类

| 类型 | 说明 | 接口 |
|------|------|------|
| `deepseek` | Deepseek 官方余额 | `GET /user/balance` |
| `stepfun` | StepFun 阶跃星辰 | `GET /v1/accounts` |
| `siliconflow` | SiliconFlow 硅基流动（国内/国际） | `GET /v1/user/info` |
| `openrouter` | OpenRouter | `GET /api/v1/credits` |
| `novita` | Novita AI（金额 ÷10000） | `GET /v3/user/balance` |
### Coding Plan / TokenPlan

| 类型 | 说明 | 接口 |
|------|------|------|
| `kimi` | Kimi For Coding | `GET /coding/v1/usages` |
| `zhipu` | 智谱 GLM（国内/国际/团队版） | `GET /api/monitor/usage/quota/limit` |
| `minimax` | MiniMax（国内/国际） | `GET /v1/api/openplatform/coding_plan/remains` |
| `sensenova` | 商汤 Sensenova | `GET /lite/console/v1/user/coding-plan/usages` |
| `zenmux` | ZenMux | `GET {base_url}` |
| `volcengine` | 火山方舟 Agent/Coding Plan（AK/SK 签名 V4） | `POST open.volcengineapi.com` |

### 官方订阅（OAuth）

| 类型 | 说明 | 接口 |
|------|------|------|
| `claude_official` | Claude 官方订阅 | `GET api.anthropic.com/api/oauth/usage` |
| `codex_official` | Codex / ChatGPT 订阅 | `GET chatgpt.com/backend-api/wham/usage` |
| `gemini_official` | Gemini CLI 订阅 | `POST cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota` |
| `grok_build` | Grok Build 订阅（gRPC-web） | `POST grok.com GetGrokCreditsConfig` |
| `github_copilot` | GitHub Copilot | `GET api.github.com/copilot_internal/user` |
| `opencode_go` | OpenCode Go 订阅 | `GET opencode.ai/zen/go/v1/usage` |

### 网关 / 通用

| 类型 | 说明 | 接口 |
|------|------|------|
| `newapi` | NewAPI / one-api 及各类开源网关 | `GET /api/user/self` |
| `openai_billing` | OpenAI 风格计费（多数中转/TokenPlan 服务） | `GET /v1/dashboard/billing/*` |
| `custom_http` | 通用自定义 HTTP，前端配置即可 | 自定义 |

## 自定义提供商（代码扩展）

这是本项目的核心扩展点。编辑 **`providers.py`**，在文件末尾追加一个类即可。

```python
@register("my_provider", "我的服务商", "这是示例")
class MyProviderAdapter(ProviderAdapter):
    fields = [
        {"key": "api_key", "label": "API Key", "type": "password", "required": True},
        {"key": "base_url", "label": "站点地址", "type": "text", "required": True},
    ]

    def query(self, cfg):
        api_key = cfg["api_key"].strip()
        base = cfg["base_url"].rstrip("/")
        # 调用你自己的查询逻辑（_http 返回 (status, raw_bytes)，用 _parse_resp 解析 JSON）
        status, raw = self._http("GET", f"{base}/api/balance",
                                 headers={"Authorization": f"Bearer {api_key}"})
        data = self._parse_resp(raw, status)
        if status >= 400:
            return {"ok": False, "error": f"HTTP {status}: {data}"}
        return {
            "ok": True,
            "rows": [
                {"label": "总余额", "value": str(data["balance"]), "unit": "USD", "emph": True},
                {"label": "已用", "value": str(data["used"]), "unit": "USD"},
            ],
        }
```

保存后**重启服务**，前端"添加提供商"里就会出现你的新服务商。

### 返回结果格式

`query()` 需要返回归一化结果：

```python
# 成功
{"ok": True, "rows": [
    {"label": "总余额", "value": "12.34", "unit": "USD", "emph": True},  # emph=True 会放大高亮
    {"label": "已用",   "value": "5.67", "unit": "USD"},
]}
# 失败
{"ok": False, "error": "错误信息"}
```

辅助方法：
- `self._http(method, url, headers, body, raw_body, timeout)` —— 发送请求，返回 `(status, raw_bytes)`。`body` 为 dict 时自动 JSON 序列化；`raw_body` 为 bytes 时原样发送（gRPC-web 等）。
- `self._parse_resp(raw, status)` —— 把响应字节解析为 JSON（可解析时）或文本。
- `self._f64(data, "a.b[0].c", default)` —— 兼容数字/字符串的字段提取。
- `self._fmt_ts(ts)` —— 秒/毫秒时间戳转字符串。

## 打包为 exe

需要先安装 PyInstaller：

```bash
pip install pyinstaller
```

然后执行：

```powershell
pyinstaller --onefile --name "AI用量查询" `
  --add-data "index.html;." `
  --add-data "particles.bundle.js;." `
  --console server.py
```

- `--onefile`：生成单个 exe（产物在 `dist\AI用量查询.exe`）
- `--add-data "index.html;."`：把前端页面打进 exe（Windows 用 `;` 分隔，Linux/macOS 用 `:`）
- `--console`：保留控制台窗口；发布版可换 `--noconsole`（无日志窗口）

打包后 `config.json` / `usage.db` 会生成在 **exe 所在目录**（持久化），exe 可放在任意文件夹运行。

## 文件结构

```
ai用量查询/
├── server.py           # 本地服务（托管页面 + 查询 API + 用量代理 + 统计 API）
├── providers.py        # 余额/套餐查询适配器注册表（在此扩展新服务商）
├── usage_tracking.py   # 用量存储（SQLite）+ token 解析 + 成本计算 + 聚合查询
├── proxy.py            # 本地用量代理（拦截并记录请求）
├── session_sync.py     # 会话日志导入（全局用量）
├── index.html          # 前端页面（含 Dashboard）
├── particles.bundle.js # 背景粒子效果（来自 ip_find 参考项目）
├── config.json         # 提供商配置（密钥），首次保存后生成
└── usage.db            # 用量统计数据库（SQLite），首次写入后生成

dist/AI用量查询.exe     # PyInstaller 打包产物
```

> 测试脚本（`test_*.py`）与 `import_ccswitch.py` 属开发/维护工具，存放于
> `%TEMP%\opencode\ai_usage_query_aux\`，需要时拷回程序目录即可运行。

## 安全说明

- 服务默认只绑定 `127.0.0.1`，仅本机可访问。
- API Key 保存在本机 `config.json`（明文）。请勿将该文件提交到公开仓库或暴露给他人。
- 如需修改端口/主机，编辑 `server.py` 顶部 `HOST` / `PORT`。

## 许可证

MIT
