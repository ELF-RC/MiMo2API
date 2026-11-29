# MiMo2API

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-teal)](https://fastapi.tiangolo.com/)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

将**小米 MiMo AI Studio** 网页端对话转换为 **OpenAI 兼容 API**，支持多模态（文本 + 图片 + 文件）、工具调用（Function Calling）、深度思考、多账号负载均衡。

> 📖 [English Version](README_EN.md)

Fork 自 https://github.com/Fly143/MiMo2API

## 目录

- [特性](#特性)
- [快速开始](#快速开始)
- [管理后台](#管理后台)
- [配置凭证](#配置凭证)
- [API 使用](#api-使用)
- [TTS 语音合成](#tts-语音合成)
- [ASR 语音识别](#asr-语音识别)
- [项目结构](#项目结构)
- [配置参考](#配置参考)
- [运行时数据](#运行时数据)
- [限制与已知问题](#限制与已知问题)
- [常见问题](#常见问题)
- [免责声明](#免责声明)
- [许可](#许可)

## 特性

- **OpenAI 完全兼容** — `/v1/chat/completions`（流式/非流式）、`/v1/models`、`/v1/responses` 全套端点，可直接对接 ChatBox、NextChat、LobeChat、OpenCode 等任意 OpenAI 客户端或 SDK
- **零安装运行** — FastAPI / uvicorn / httpx / pydantic 等纯 Python 依赖已内嵌在 `libs/`，`main.py` 启动时自动加入 `sys.path`，**无需 `pip install`**，`python3 main.py` 即可运行
- **工具调用（Function Calling）** — 6 种提取策略覆盖 MiMoML、`<antml:invoke>`、TOOL_CALL 标签、JSON、XML、`<function_call>`；优先采用上游原生 `toolCalls`；自动清洗响应中的工具残留
- **工具归属拆分** — 客户端声明过的工具原样回传；内置 `list_files` / `shell` / `contexts_tool` 由服务端执行，结果即回复（非流式）或跨轮回灌（流式）
- **流式筛分** — 有工具调用时实时分离正文与工具调用内容，客户端可边收边显示，无需等全文
- **多模态支持** — 图片（URL / base64）与文本文件自动完成三步上传（`genUploadInfo` → `PUT` → `resource/parse`），以 `multiMedias` 传给上游
- **深度思考** — `reasoning_effort` 纯透传；自动分离 `thinking` 块，输出 `reasoning` / `reasoning_content`
- **多账号池** — 管理面板配置多个账号；对话↔账号粘性绑定，同一对话固定同一账号，降低限频风险
- **会话续接** — 消息指纹匹配复用 MiMo `conversationId`，多轮对话不丢上下文；过期会话后台自动清理
- **上下文压缩** — 超长对话滚动摘要（可配外部摘要模型省额度）或直接裁剪
- **TTS / ASR** — 兼容 OpenAI `/v1/audio/speech` 与 `/v1/audio/transcriptions`
- **管理完善** — 账号导入/测试、用量统计、运行日志查看、明暗主题管理面板
- **凭证加密** — 敏感字段落盘用 Fernet 加密（`enc:v1:` + `data/.secret_key`）

## 快速开始

前置条件：**Python 3.10+**（不需要安装任何第三方包）。

```bash
git clone https://github.com/ELF-RC/MiMo2API.git
cd MiMo2API
python3 main.py
```

首次启动会：

1. 自动创建 `data/config.json`（默认 API Key `sk-mimo`、管理密码 `admin`）与加密密钥 `data/.secret_key`
2. 从上游拉取当前可用模型列表
3. 在 `http://localhost:8080` 启动服务

后台运行与停止：

```bash
nohup python3 main.py > mimo.log 2>&1 &
pkill -f "python main.py"
```

## 管理后台

| 项 | 默认值 |
|----|--------|
| 地址 | `http://localhost:8080` |
| 用户名 | `admin`（固定） |
| 密码 | `admin`（`data/config.json` → `admin_password`） |
| 调用 API Key | `sk-mimo`（`data/config.json` → `api_keys`） |

浏览器会弹出 HTTP Basic 登录框；curl 用 `-u admin:admin`。登录后可以：

- 导入 / 测试 / 删除 MiMo 账号（Cookie 或 cURL）
- 查看用量统计、运行日志（`data/logs/`）
- 切换明暗主题、修改管理密码
- 配置摘要模型、压缩模式

**忘记密码 / 登录报密码错误**（通常是 `data/.secret_key` 与 `data/config.json` 不配套）时，先停止服务再执行：

```bash
python3 reset_admin_password.py            # 生成随机密码并打印
python3 reset_admin_password.py 你的新密码  # 指定新密码
```

## 配置凭证

打开管理面板进行配置。

### 方法 1：Cookie 导入

1. 访问 https://aistudio.xiaomimimo.com 并登录
2. 打开 **开发者工具** → **Application** → **Storage → Cookies**
3. 找到三个关键 Cookie：
   - `serviceToken` — 服务凭证（最重要）
   - `userId` — 用户 ID（纯数字）
   - `xiaomichatbot_ph` — 会话标识
4. 填入管理面板 → 保存（导入时会自动发一条探活消息，成功后立即删除临时会话）

> **自动续期：** `serviceToken` 约 24 小时过期。在账号里补填 `passToken`（以及 `cUserId`）后，代理会在临近过期或收到 401/403 时自动续期，不必反复手动导入。

### 方法 2：cURL 导入

1. 登录 aistudio.xiaomimimo.com
2. 打开 **开发者工具** → **Network**，发送一条消息，找到 `chat` 请求（SSE 类型）
3. 右键 → **Copy as cURL**，粘贴到管理面板 → 自动解析并保存

### 多账号管理

- 支持添加多个账号，新对话自动分配到当前负载最低的账号
- 同一对话固定使用同一账号（对话↔账号粘性），避免上下文漂移与单账号限频
- 同一 `userId` 重复导入会自动更新，不会重复添加

### 凭证加密存储

`serviceToken` / `userId` / `xiaomichatbot_ph` / `passToken` / `cUserId` / `admin_password` 落盘时用 **Fernet** 加密（`enc:v1:` 前缀），密钥在 `data/.secret_key`。

- `data/` 已在 `.gitignore` 中
- 首次保存自动生成 `.secret_key`
- **备份时必须同时备份 `data/config.json` 和 `data/.secret_key`**，丢了密钥密文无法恢复

## API 使用

所有 `/v1/*` 接口都支持 `Authorization: Bearer sk-mimo` 或 `x-api-key: sk-mimo` 鉴权。

### 1. 列出模型

```bash
curl http://localhost:8080/v1/models \
  -H "Authorization: Bearer sk-mimo"
```

模型列表从 `https://aistudio.xiaomimimo.com/open-apis/bot/config` 的 `modelConfigListNg` 实时探测，按 chat / tts / asr 分类，各自只保留最高版本系列；`owned_by` 标明类别，`context_length` / `max_output_tokens` 随模型给出。ultra 系模型（fastchat 网关独占）在服务端开启时也会列出。

### 2. 文本对话

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5",
    "messages": [
      {"role": "user", "content": "你好，请用中文回复"}
    ]
  }'
```

### 3. 流式对话

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5",
    "messages": [{"role": "user", "content": "讲个故事"}],
    "stream": true,
    "stream_options": {"include_usage": true}
  }'
```

返回标准 SSE 流（`data: ...`），以 `data: [DONE]` 结束。支持 OpenAI 常用参数：`temperature`、`top_p`、`max_tokens` / `max_completion_tokens`、`reasoning_effort`、`passthrough`、`stream_options.include_usage` 等；不支持的参数会被优雅忽略。

### 4. 多模态（图片理解）

URL 方式：

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5",
    "messages": [{
      "role": "user",
      "content": [
        {"type": "text", "text": "这张图片里有什么？"},
        {"type": "image_url", "image_url": {"url": "https://example.com/photo.jpg"}}
      ]
    }]
  }'
```

Base64 方式把 `url` 换成 `data:image/jpeg;base64,...` 即可。代理会自动完成上传三步流程，再把 `multiMedias` 传给聊天接口。

### 5. 文件上传（文本文件）

支持 `.txt`、`.md`、`.py`、`.json`、`.yaml` 等纯文本文件，MiMo 按 token 预算读取内容：

```bash
BASE64=$(base64 -w0 yourfile.md)

curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d "{
    \"model\": \"mimo-v2.5-pro\",
    \"messages\": [{
      \"role\": \"user\",
      \"content\": [
        {\"type\": \"text\", \"text\": \"总结这个文件\"},
        {\"type\": \"file\", \"file\": {\"filename\": \"yourfile.md\", \"file_data\": \"$BASE64\"}}
      ]
    }]
  }"
```

文件同样走 MiMo 原生上传流程（`mediaType: "file"`）。

### 6. 工具调用（Function Calling）

MiMo 网页 API 本身不支持 OpenAI function calling，本代理通过**提示词注入 + 多策略提取 + 服务端执行**实现：

- **客户端工具** — 客户端在 `tools` 里声明过的同名工具，会以标准 `tool_calls` 返回（流式）或 `function_call`（Responses），由客户端执行后以 `role: "tool"` 回传
- **服务端工具** — 内置 `list_files`（列目录）、`shell`（执行命令，默认 10 秒超时并拦截危险命令）、`contexts_tool`（跨轮次记录重要信息），非流式时由服务端直接执行，结果以正文返回

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-pro",
    "messages": [{"role": "user", "content": "用 list_files 工具查看当前目录有哪些文件"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "list_files",
        "description": "列出目录中的文件与文件夹。",
        "parameters": {
          "type": "object",
          "properties": {"path": {"type": "string", "description": "目录路径，默认当前目录"}},
          "required": []
        }
      }
    }]
  }'
```

支持的提取格式：MiMoML（`<|MiMoML|tool_calls>`）、`<antml:invoke>`、`TOOL_CALL:`、JSON、`<tool_call>` XML、`<function_call>`，并带噪声容错、JSON 修复、Schema 归一化、CDATA 保护与残留清理。上游原生 `toolCalls`（新版模型）会被优先采用。

### 7. 深度思考

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-pro",
    "messages": [{"role": "user", "content": "证明根号 2 是无理数"}],
    "reasoning_effort": "high",
    "stream": true
  }'
```

流式响应中思考内容以 `reasoning`（及 `reasoning_content`）字段输出，正文与思考自动分离。

### 8. 模型发现与刷新

```bash
# 强制刷新
curl -X POST http://localhost:8080/v1/models/refresh \
  -H "Authorization: Bearer sk-mimo"
```

> 模型 ID 以上游实际返回为准，不要写死；对话模型已多次迭代（v2.x 系列），旧 ID 可能已下线。

### 9. Responses API

OpenAI Responses 格式完整实现，端点如下：

| 端点 | 方法 | 说明 |
|------|------|------|
| `/v1/responses` | POST | 创建 Response（流式/非流式） |
| `/v1/responses/input_tokens` | POST | 估算 input tokens（本地启发式） |
| `/v1/responses/compact` | POST | 压缩指定 response |
| `/v1/responses/{id}/compact` | POST | 按 ID 压缩 response |
| `/v1/responses/{id}/cancel` | POST | 取消 response |
| `/v1/responses/{id}` | GET | 查询 response |
| `/v1/responses/{id}/input_items` | GET | 查询 input items |
| `/v1/responses/{id}` | DELETE | 删除 response |

```bash
curl http://localhost:8080/v1/responses \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-pro",
    "input": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

支持 `instructions`、`tools`（顶层 `name` 格式，也兼容 `function` 嵌套）、`text.format`（json_object / json_schema）、`previous_response_id` / `conversation`（会话链固定同一账号）、工具调用与思考链。输出顺序为 reasoning → function_call → message。

## TTS 语音合成

端点：`POST /v1/audio/speech`（OpenAI 兼容）

| Model ID | 功能 | 说明 |
|----------|------|------|
| `mimo-v2.5-tts` | 预置音色合成 | 支持唱歌模式，不支持音色设计 / 复刻 |
| `mimo-v2.5-tts-voicedesign` | 文本描述定制音色 | 不支持唱歌、预置音色与复刻 |
| `mimo-v2.5-tts-voiceclone` | 音频样本复刻音色 | `voice` 传参考音频 base64 |

```bash
curl -X POST http://localhost:8080/v1/audio/speech \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-tts",
    "input": "你好，世界！",
    "voice": "alloy",
    "style": "温柔自然的女声，语速适中"
  }' \
  --output speech.wav
```

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| model | string | mimo-v2.5-tts | 模型名 |
| input | string | (必需) | 要合成的文本 |
| voice | string | alloy | 音色名；voiceclone 时为参考音频 base64 |
| speed | float | 1.0 | 语速 0.5~2.0 |
| response_format | string | wav | 返回格式 |
| style | string | (空) | voicedesign 的音色描述 / 风格提示 |

预置音色映射：`alloy`→冰糖、`echo`→茉莉、`fable`→白桦、`onyx`→苏打、`nova`→Mia、`shimmer`→Chloe（另支持 Milo / Dean 等原生音色 ID）。支持 `(唱歌)` 标签与 `[叹气]`、`[轻笑]` 等细粒度音频标签。

## ASR 语音识别

端点：`POST /v1/audio/transcriptions`（OpenAI Whisper 兼容）

```bash
curl -X POST http://localhost:8080/v1/audio/transcriptions \
  -H "Authorization: Bearer sk-mimo" \
  -F "file=@audio.mp3" \
  -F "language=zh"
```

| 参数 | 默认值 | 说明 |
|------|--------|------|
| file | (必需) | 音频文件，支持 wav / mp3，base64 后 ≤10MB |
| model | mimo-v2.5-asr | 模型名（可忽略） |
| language | auto | auto / zh / en 等 |
| response_format | json | json 或 text |

支持中英双语、粤语/吴语/闽南语/四川话等方言，自动断句加标点。

## 项目结构

```
MiMo2API/
├── main.py                  # 入口：libs/ 引导、日志、FastAPI、uvicorn
├── reset_admin_password.py  # 重置管理密码 CLI
├── LICENSE                  # MIT 许可证
├── app/
│   ├── routes.py            # OpenAI 兼容路由 / 管理后台 API
│   ├── mimo_client.py       # 上游 HTTP/SSE 客户端
│   ├── anthropic_routes.py  # Anthropic Messages 兼容层（当前未挂载）
│   ├── anthropic.py         # Anthropic ↔ OpenAI 格式转换（未挂载）
│   ├── batch.py             # Anthropic 批量任务（未挂载）
│   ├── models.py            # Pydantic 数据模型
│   ├── config.py            # 配置管理（加密落盘、多账号绑定）
│   ├── token_manager.py     # serviceToken 续期
│   ├── login_capture.py     # Playwright 手动登录抓 Cookie（可选工具）
│   ├── session_store.py     # 会话指纹续接 / 过期清理
│   ├── context_compressor.py# 上下文压缩调度
│   ├── context_manager.py   # 摘要 / token 估算
│   ├── summary_model.py     # 摘要模型调用（可选外部模型）
│   ├── contexts_tool.py     # contexts_tool 定义与实现
│   ├── tool_call.py         # 工具调用注入 + 多策略提取
│   ├── tool_sieve.py        # 流式正文/工具调用筛分
│   ├── tools.py             # 服务端工具注册表（list_files / shell）
│   ├── usage_store.py       # 用量统计
│   ├── response_store.py    # Responses API 记录
│   ├── logging_setup.py     # 按日分文件日志
│   ├── paths.py             # data/ 路径
│   ├── pure_crypto.py       # 纯 Python Fernet
│   ├── utils.py             # 消息构建 / 媒体上传 / cURL 解析
│   ├── auth.py              # 管理页 Basic Auth
│   └── __init__.py
├── libs/                    # 内嵌纯 Python 依赖（无需 pip install）
├── web/index.html           # 管理面板
└── data/                    # 运行时生成（配置/密钥/会话/日志/用量）
```

> `anthropic_routes.py` / `anthropic.py` / `batch.py` 为 Anthropic Messages 兼容层，当前 `main.py` 未挂载，保留以备后续启用。

## 配置参考

`data/config.json`（首次启动自动生成；敏感字段为 `enc:v1:` 密文，不建议手改）：

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `api_keys` | 逗号分隔的 API Key 列表 | `sk-mimo` |
| `admin_password` | 管理页密码（加密） | `admin` |
| `mimo_accounts` | MiMo 账号列表，见下 | `[]` |
| `models` | 自定义模型列表（空=自动探测） | `[]` |
| `tools_passthrough` | 工具注入档位：false=注入工具清单（推荐） | `false` |
| `compression_mode` | `compress`（滚动摘要）/ `truncate`（裁剪） | `compress` |
| `summary_api_url` / `summary_api_key` / `summary_model` | 可选外部摘要模型（省 MiMo 额度） | 空 |

`mimo_accounts[]` 字段：

| 字段 | 必填 | 说明 |
|------|------|------|
| `service_token` | ✅ | `serviceToken`（加密存储） |
| `user_id` | ✅ | `userId`（加密存储） |
| `xiaomichatbot_ph` | ✅ | 会话标识（加密存储） |
| `pass_token` | 可选 | `passToken`，用于自动续期（加密存储） |
| `c_user_id` | 可选 | `cUserId`，配合续期（加密存储） |
| `login_time` / `last_test` / `is_valid` | 自动 | 导入时间 / 最后测试 / 有效性 |

**环境变量：**

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PORT` | `8080` | 监听端口 |
| `HOST` | `0.0.0.0` | 监听地址（设 `127.0.0.1` 仅本机可访问） |
| `MIMO_CLIENT_TIMEOUT` | `0`（不限） | 上游整条流超时（秒） |
| `MIMO_LOG_LEVEL` | `INFO` | 日志级别 |
| `MIMO_LOG_KEEP_DAYS` | `30` | 日志保留天数 |
| `MIMO_MAX_QUERY_CHARS` | `1048576` | 单次查询字符上限 |
| `MIMO_REFRESH_URL` | 小米 serviceLogin | 续期端点（可覆盖） |
| `MIMO_REFRESH_SID` | `mimo_ai_studio` | 续期服务 sid |
| `MIMO_REFRESH_BEFORE_SEC` | `72000` | 提前多久主动续期（秒） |

## 运行时数据

所有可变数据都在 `data/`（首次启动自动创建）：

| 文件 | 说明 |
|------|------|
| `config.json` | 应用配置（敏感字段加密） |
| `.secret_key` | 加密密钥（**与 config.json 一起备份**） |
| `sessions.json` | 会话指纹↔conversationId（3 天 TTL，每账号最多 20 条） |
| `usage.json` | 用量统计 |
| `responses.json` | Responses API 记录 |
| `contexts.json` | contexts_tool 跨轮次记录 |
| `logs/mimo2api-YYYY-MM-DD.log` | 按日分文件运行日志 |

## 限制与已知问题

| 限制 | 说明 |
|------|------|
| Token 有效期 | `serviceToken` 约 24h；填 `passToken` 可自动续期。过期后普通聊天可能仍可用，但多模态识图会静默失效；管理面板「测试连接」只验证普通 chat |
| 并发限制 | 取决于 MiMo 服务端限制（通常每账号 1~2 并发），多账号可缓解；本代理默认同账号串行请求 |
| 不支持 Embeddings | `/v1/embeddings` 返回 501 |
| 非流式实际走 SSE | MiMo 只提供 SSE，非流式请求会缓冲整条流后合并返回 |
| Anthropic API | 兼容层代码保留，但当前未挂载；如需使用需在 `main.py` 注册路由 |
| 模型 ID | 以上游 `/v1/models` 自动发现为准，旧模型可能已下线，不要写死 |

## 常见问题

**Q: 返回 401 "invalid api key"？**
A: 检查 `Authorization: Bearer <key>` 或 `x-api-key` 是否与 `api_keys` 一致（默认 `sk-mimo`）。

**Q: 返回 503 "no mimo account"？**
A: 管理面板未配置账号或账号全部失效，重新导入 Cookie。

**Q: 图片上传失败 / 模型说没看到图片？**
A: 先确认 `serviceToken` 未过期。修复步骤：浏览器打开 https://aistudio.xiaomimimo.com → **退出登录**（必须退出，不能只刷新）→ 重新登录 → 管理面板重新导入 Cookie。若是账号被限制，换账号。

**Q: tool_call 没有被提取？**
A: 查看 `data/logs/` 确认模型输出格式；推荐用 pro 模型并保持 `tools_passthrough=false`（注入工具清单，遵守率更高）。

**Q: 可以部署到公网吗？**
A: 可以。建议 `HOST=127.0.0.1` + Nginx 反代，务必修改默认 API Key 与管理密码，并用 HTTPS。

**Q: 换机器 / 重装后登录一直报密码错误？**
A: `data/.secret_key` 与 `data/config.json` 不配套（密文解不开）。用 `python3 reset_admin_password.py` 重置密码并重新导入账号 Cookie。

## 免责声明

- 本项目仅供**个人学习、研究与自用**，与小米公司及其关联方无任何关系，非官方项目。
- 使用者应自行确保使用行为符合小米 MiMo AI Studio 的服务条款及当地法律法规。因使用本项目产生的一切后果（包括但不限于账号受限或封禁、服务中断、数据丢失、法律风险）均由使用者自行承担。
- 请勿将本项目用于商业用途、批量滥用、绕过付费或任何侵害他人权益的行为。
- 本项目按「现状」提供，不提供任何明示或暗示的担保，作者不对可用性、稳定性与安全性作任何承诺。
- 账号凭证仅保存在本地 `data/` 目录，请妥善保管并定期备份；请勿在公开环境暴露服务或沿用默认密钥。

## 许可

本项目采用 MIT 协议，详见 [LICENSE](LICENSE)。

---

**致谢：**

- 小米 MiMo AI Studio 提供的基础 API 服务
- [GoblinHonest/mimo2api_mimoapi](https://github.com/GoblinHonest/mimo2api_mimoapi) — 会话指纹续接设计参考
- [CJackHwang/ds2api](https://github.com/CJackHwang/ds2api) — 工具调用格式与流式筛分设计参考


