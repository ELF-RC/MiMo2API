# MiMo2API

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-teal)](https://fastapi.tiangolo.com/)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

Turn the **Xiaomi MiMo AI Studio** web chat into an **OpenAI-compatible API**, with multimodal input (text + images + files), function calling, deep reasoning, and multi-account load balancing.

> 📖 [中文版本](README.md)

Forked from https://github.com/Fly143/MiMo2API

## Table of Contents

- [Features](#features)
- [Quick Start](#quick-start)
- [Admin Panel](#admin-panel)
- [Credentials](#credentials)
- [API Usage](#api-usage)
- [TTS](#tts)
- [ASR](#asr)
- [Project Layout](#project-layout)
- [Configuration](#configuration)
- [Runtime Data](#runtime-data)
- [Limitations](#limitations)
- [FAQ](#faq)
- [Disclaimer](#disclaimer)
- [License](#license)

## Features

- **OpenAI compatible** — `/v1/chat/completions` (streaming and non-streaming), `/v1/models`, and the full `/v1/responses` surface; works with ChatBox, NextChat, LobeChat, OpenCode, and any OpenAI SDK/client
- **Zero-install runtime** — FastAPI / uvicorn / httpx / pydantic and friends are vendored under `libs/`, prepended to `sys.path` at startup. **No `pip install` needed**; `python3 main.py` is enough
- **Function calling** — six extraction strategies (MiMoML, `<antml:invoke>`, `TOOL_CALL`, JSON, XML, `<function_call>`), native upstream `toolCalls` preferred, residual markup cleaned up
- **Tool ownership split** — tools the client declared are returned as standard `tool_calls`; built-in `list_files` / `shell` / `contexts_tool` run server-side and their results become the reply (non-streaming) or are fed back in later turns (streaming)
- **Streaming sieve** — separates body text from tool-call markup in real time so clients can render incrementally
- **Multimodal** — images (URL / base64) and text files go through the three-step upload flow (`genUploadInfo` → `PUT` → `resource/parse`) and are passed upstream as `multiMedias`
- **Deep reasoning** — `reasoning_effort` is passed through; `thinking` blocks are split out into `reasoning` / `reasoning_content`
- **Multi-account pool** — conversations are sticky-bound to accounts, so the same conversation always uses the same account, reducing rate limits
- **Session continuation** — message fingerprints reuse the upstream `conversationId`; stale sessions are cleaned up in the background
- **Context compression** — rolling summarization (optionally with an external summary model) or truncation for long histories
- **TTS / ASR** — OpenAI `/v1/audio/speech` and `/v1/audio/transcriptions`
- **Admin tooling** — account import/test, usage stats, runtime log viewer, light/dark admin UI
- **Encrypted credentials** — sensitive fields are stored with Fernet (`enc:v1:` + `data/.secret_key`)

## Quick Start

Requirements: **Python 3.10+** (no third-party packages required).

```bash
git clone https://github.com/ELF-RC/MiMo2API.git
cd MiMo2API
python3 main.py
```

On first start the service will:

1. create `data/config.json` (default API key `sk-mimo`, admin password `admin`) and the encryption key `data/.secret_key`
2. discover the currently available upstream models
3. serve at `http://localhost:8080`

Background usage:

```bash
nohup python3 main.py > mimo.log 2>&1 &
pkill -f "python main.py"
```

## Admin Panel

| Item | Default |
|------|---------|
| URL | `http://localhost:8080` |
| Username | `admin` (fixed) |
| Password | `admin` (`data/config.json` → `admin_password`) |
| API key | `sk-mimo` (`data/config.json` → `api_keys`) |

The browser shows an HTTP Basic login prompt; curl uses `-u admin:admin`. From the panel you can import/test/delete MiMo accounts (cookie or cURL), view usage stats and runtime logs, toggle themes, change the admin password, and configure the summary model.

**Forgot the password** (or login keeps failing because `data/.secret_key` no longer matches `data/config.json`) — stop the service first, then:

```bash
python3 reset_admin_password.py            # generate a random password
python3 reset_admin_password.py newpass    # set a specific password
```

## Credentials

Open the admin panel to configure.

### Option 1: Cookie import

1. Sign in at https://aistudio.xiaomimimo.com
2. Open **DevTools** → **Application** → **Storage → Cookies**
3. Copy three cookies:
   - `serviceToken` — the main credential
   - `userId` — numeric user id
   - `xiaomichatbot_ph` — session marker
4. Paste them into the panel and save (a probe message is sent and its temporary conversation is deleted immediately)

> **Auto-renewal:** `serviceToken` lasts about 24 hours. Add `passToken` (and optionally `cUserId`) to the account and the proxy will renew it shortly before expiry or on 401/403, with a cooldown and random delay to avoid replays of the login request.

### Option 2: cURL import

1. Sign in at aistudio.xiaomimimo.com
2. Open **DevTools** → **Network**, send a message, find the `chat` request (SSE)
3. Right-click → **Copy as cURL**, paste into the panel

### Multiple accounts

- New conversations are assigned to the least-loaded account
- A conversation stays on one account (sticky binding), avoiding context drift and per-account rate limits
- Re-importing the same `userId` updates the account instead of duplicating it

### Encrypted storage

`serviceToken` / `userId` / `xiaomichatbot_ph` / `passToken` / `cUserId` / `admin_password` are encrypted at rest with **Fernet** (`enc:v1:` prefix); the key lives in `data/.secret_key`.

- `data/` is git-ignored
- `.secret_key` is generated on first save
- **Back up `data/config.json` and `data/.secret_key` together** — without the key the ciphertext is unrecoverable

## API Usage

Every `/v1/*` endpoint accepts `Authorization: Bearer sk-mimo` or `x-api-key: sk-mimo`.

### 1. List models

```bash
curl http://localhost:8080/v1/models \
  -H "Authorization: Bearer sk-mimo"
```

The list is discovered live from `modelConfigListNg` at `https://aistudio.xiaomimimo.com/open-apis/bot/config`, grouped by chat / tts / asr and trimmed to the latest series in each group. `owned_by` marks the kind and `context_length` / `max_output_tokens` are included where known. Ultra models (fastchat gateway only) are listed when enabled upstream.

### 2. Chat completion

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5",
    "messages": [{"role": "user", "content": "Hello, answer in English"}]
  }'
```

### 3. Streaming

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5",
    "messages": [{"role": "user", "content": "Tell me a story"}],
    "stream": true,
    "stream_options": {"include_usage": true}
  }'
```

Standard SSE terminated by `data: [DONE]`. Supported OpenAI parameters include `temperature`, `top_p`, `max_tokens` / `max_completion_tokens`, `reasoning_effort`, `passthrough`, and `stream_options.include_usage`; unsupported ones are ignored gracefully.

### 4. Images

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5",
    "messages": [{
      "role": "user",
      "content": [
        {"type": "text", "text": "What is in this image?"},
        {"type": "image_url", "image_url": {"url": "https://example.com/photo.jpg"}}
      ]
    }]
  }'
```

Base64 works the same way (`data:image/jpeg;base64,...`). The proxy performs the upload flow and passes `multiMedias` to the chat API.

### 5. Text files

Supports `.txt`, `.md`, `.py`, `.json`, `.yaml`, etc. MiMo reads as much as its token budget allows:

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
        {\"type\": \"text\", \"text\": \"Summarize this file\"},
        {\"type\": \"file\", \"file\": {\"filename\": \"yourfile.md\", \"file_data\": \"$BASE64\"}}
      ]
    }]
  }"
```

### 6. Function calling

The MiMo web API has no native function calling, so the proxy injects tool definitions, extracts calls with several strategies, and executes server-side tools:

- **Client tools** — names declared in `tools` are returned as standard `tool_calls` (streaming) or `function_call` (Responses); the client executes and returns `role: "tool"`
- **Server tools** — built-in `list_files`, `shell` (10s timeout, dangerous commands blocked), and `contexts_tool` (cross-turn memory) run on the server for non-streaming requests and their results become the reply

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-pro",
    "messages": [{"role": "user", "content": "Use list_files to list the current directory"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "list_files",
        "description": "List files and folders.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": []}
      }
    }]
  }'
```

Supported formats: MiMoML (`<|MiMoML|tool_calls>`), `<antml:invoke>`, `TOOL_CALL:`, JSON, `<tool_call>` XML, and `<function_call>`, with noise tolerance, JSON repair, schema normalization, CDATA protection, and residual cleanup.

### 7. Deep reasoning

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-pro",
    "messages": [{"role": "user", "content": "Prove that sqrt(2) is irrational"}],
    "reasoning_effort": "high",
    "stream": true
  }'
```

Reasoning is emitted as `reasoning` / `reasoning_content`, separated from the answer.

### 8. Model refresh

```bash
curl -X POST http://localhost:8080/v1/models/refresh \
  -H "Authorization: Bearer sk-mimo"
```

> Always rely on `/v1/models` — upstream model IDs change and old ones are retired.

### 9. Responses API

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/responses` | POST | Create a response (streaming or not) |
| `/v1/responses/input_tokens` | POST | Estimate input tokens locally |
| `/v1/responses/compact` | POST | Compact a response |
| `/v1/responses/{id}/compact` | POST | Compact by id |
| `/v1/responses/{id}/cancel` | POST | Cancel |
| `/v1/responses/{id}` | GET | Retrieve |
| `/v1/responses/{id}/input_items` | GET | List input items |
| `/v1/responses/{id}` | DELETE | Delete |

```bash
curl http://localhost:8080/v1/responses \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-pro",
    "input": [{"role": "user", "content": "Hello"}],
    "stream": true
  }'
```

Supports `instructions`, `tools` (top-level `name`, also accepts the `function` nesting), `text.format` (json_object / json_schema), `previous_response_id` / `conversation` (sticky account per conversation chain), tool calls, and reasoning. Output order is reasoning → function_call → message.

## TTS

Endpoint: `POST /v1/audio/speech` (OpenAI compatible)

| Model ID | Purpose | Notes |
|----------|---------|-------|
| `mimo-v2.5-tts` | Preset voices | Singing supported; no voice design/clone |
| `mimo-v2.5-tts-voicedesign` | Voice from a text description | No singing, presets, or clone |
| `mimo-v2.5-tts-voiceclone` | Clone from an audio sample | `voice` carries the reference audio as base64 |

```bash
curl -X POST http://localhost:8080/v1/audio/speech \
  -H "Authorization: Bearer sk-mimo" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mimo-v2.5-tts",
    "input": "Hello, world!",
    "voice": "nova",
    "style": "warm and natural, moderate pace"
  }' \
  --output speech.wav
```

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| model | string | mimo-v2.5-tts | Model id |
| input | string | (required) | Text to synthesize |
| voice | string | alloy | Preset voice; base64 audio for voiceclone |
| speed | float | 1.0 | 0.5–2.0 |
| response_format | string | wav | Output format |
| style | string | (empty) | voicedesign description / style hint |

Preset mapping: `alloy`→冰糖, `echo`→茉莉, `fable`→白桦, `onyx`→苏打, `nova`→Mia, `shimmer`→Chloe (plus native IDs such as Milo / Dean). Tags like `(sing)` and `[sigh]`, `[chuckle]` are supported.

## ASR

Endpoint: `POST /v1/audio/transcriptions` (OpenAI Whisper compatible)

```bash
curl -X POST http://localhost:8080/v1/audio/transcriptions \
  -H "Authorization: Bearer sk-mimo" \
  -F "file=@audio.mp3" \
  -F "language=en"
```

| Parameter | Default | Description |
|-----------|---------|-------------|
| file | (required) | wav / mp3, base64 size ≤ 10MB |
| model | mimo-v2.5-asr | Model id (optional) |
| language | auto | auto / zh / en / … |
| response_format | json | json or text |

Handles Mandarin/English plus Cantonese, Wu, Hokkien, Sichuanese and other dialects, with automatic punctuation.

## Project Layout

```
MiMo2API/
├── main.py                  # entry: libs/ bootstrap, logging, FastAPI, uvicorn
├── reset_admin_password.py  # admin password reset CLI
├── LICENSE                  # MIT license
├── app/
│   ├── routes.py            # OpenAI-compatible routes + admin API
│   ├── mimo_client.py       # upstream HTTP/SSE client
│   ├── anthropic_routes.py  # Anthropic Messages layer (not mounted)
│   ├── anthropic.py         # Anthropic ↔ OpenAI conversion (not mounted)
│   ├── batch.py             # Anthropic batches (not mounted)
│   ├── models.py            # Pydantic models
│   ├── config.py            # config manager (encrypted, account binding)
│   ├── token_manager.py     # serviceToken renewal
│   ├── login_capture.py     # Playwright cookie capture (optional tool)
│   ├── session_store.py     # fingerprint continuation / expiry
│   ├── context_compressor.py# compression scheduler
│   ├── context_manager.py   # summarization / token estimation
│   ├── summary_model.py     # optional external summary model
│   ├── contexts_tool.py     # contexts_tool definition
│   ├── tool_call.py         # tool injection + extraction
│   ├── tool_sieve.py        # streaming body/tool sieve
│   ├── tools.py             # server-side tool registry
│   ├── usage_store.py       # usage stats
│   ├── response_store.py    # Responses records
│   ├── logging_setup.py     # daily logs
│   ├── paths.py             # data/ paths
│   ├── pure_crypto.py       # pure-python Fernet
│   ├── utils.py             # message building / uploads / cURL parsing
│   ├── auth.py              # admin basic auth
│   └── __init__.py
├── libs/                    # vendored pure-python dependencies
├── web/index.html           # admin panel
└── data/                    # created at runtime (config/key/sessions/logs/usage)
```

> `anthropic_routes.py` / `anthropic.py` / `batch.py` are an Anthropic Messages compatibility layer that `main.py` does not mount; they are kept for potential future use.

## Configuration

`data/config.json` (created on first start; sensitive fields are `enc:v1:` ciphertext — do not edit by hand):

| Key | Description | Default |
|-----|-------------|---------|
| `api_keys` | Comma-separated API keys | `sk-mimo` |
| `admin_password` | Admin password (encrypted) | `admin` |
| `mimo_accounts` | MiMo accounts, see below | `[]` |
| `models` | Custom model list (empty = auto-discover) | `[]` |
| `tools_passthrough` | Tool injection mode; false injects the tool list (recommended) | `false` |
| `compression_mode` | `compress` (rolling summary) / `truncate` | `compress` |
| `summary_api_url` / `summary_api_key` / `summary_model` | Optional external summary model | empty |

`mimo_accounts[]` fields:

| Field | Required | Description |
|-------|----------|-------------|
| `service_token` | ✅ | `serviceToken` (encrypted) |
| `user_id` | ✅ | `userId` (encrypted) |
| `xiaomichatbot_ph` | ✅ | Session marker (encrypted) |
| `pass_token` | optional | `passToken` for auto-renewal (encrypted) |
| `c_user_id` | optional | `cUserId` for renewal (encrypted) |
| `login_time` / `last_test` / `is_valid` | auto | Import time / last test / validity |

**Environment variables:**

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `8080` | Listen port |
| `HOST` | `0.0.0.0` | Listen address (`127.0.0.1` for local-only) |
| `MIMO_CLIENT_TIMEOUT` | `0` (none) | Upstream stream timeout (s) |
| `MIMO_LOG_LEVEL` | `INFO` | Log level |
| `MIMO_LOG_KEEP_DAYS` | `30` | Log retention (days) |
| `MIMO_MAX_QUERY_CHARS` | `1048576` | Max query characters |
| `MIMO_REFRESH_URL` | Xiaomi serviceLogin | Renewal endpoint override |
| `MIMO_REFRESH_SID` | `mimo_ai_studio` | Renewal service sid |
| `MIMO_REFRESH_BEFORE_SEC` | `72000` | Renew this many seconds before expiry |

## Runtime Data

Everything mutable lives under `data/` (created on first start):

| File | Description |
|------|-------------|
| `config.json` | App config (sensitive fields encrypted) |
| `.secret_key` | Encryption key (**back it up with config.json**) |
| `sessions.json` | Fingerprint ↔ conversationId (3-day TTL, max 20 per account) |
| `usage.json` | Usage stats |
| `responses.json` | Responses API records |
| `contexts.json` | contexts_tool memory |
| `logs/mimo2api-YYYY-MM-DD.log` | Daily runtime logs |

## Limitations

| Limitation | Details |
|------------|---------|
| Token lifetime | `serviceToken` lasts ~24h; `passToken` enables auto-renewal. After expiry plain chat may still work but multimodal vision degrades silently; the panel "Test" only checks plain chat |
| Concurrency | Upstream allows ~1–2 concurrent requests per account; use multiple accounts. This proxy serializes upstream calls per account by default |
| No embeddings | `/v1/embeddings` returns 501 |
| Non-streaming uses SSE | MiMo only streams; non-streaming requests buffer the entire stream |
| Anthropic API | Code retained but not mounted in `main.py` |
| Model IDs | Always use `/v1/models`; old IDs are retired |

## FAQ

**401 "invalid api key"?**
Check `Authorization: Bearer <key>` or `x-api-key` against `api_keys` (default `sk-mimo`).

**503 "no mimo account"?**
No account configured, or all invalid — re-import cookies.

**Image upload fails / the model doesn't see the image?**
Make sure `serviceToken` is fresh. Fix: open https://aistudio.xiaomimimo.com → **log out** (not just refresh) → log in → re-import the cookie. If the account is restricted, switch accounts.

**tool_call not extracted?**
Check `data/logs/`; prefer pro models and keep `tools_passthrough=false` (injects the tool list, higher compliance).

**Can I expose it publicly?**
Yes. Use `HOST=127.0.0.1` behind Nginx with HTTPS, and change the default API key and admin password.

**Login fails after moving machines?**
`data/.secret_key` no longer matches `data/config.json`. Run `python3 reset_admin_password.py`, then re-import account cookies.

## Disclaimer

- This project is for **personal learning, research, and private use only**. It is not affiliated with, endorsed by, or connected to Xiaomi or its affiliates.
- You are responsible for ensuring your use complies with the Xiaomi MiMo AI Studio terms of service and applicable laws. Any consequences arising from use of this project (including but not limited to account restrictions or bans, service interruption, data loss, or legal liability) are borne solely by the user.
- Do not use this project for commercial purposes, bulk abuse, circumventing payment, or any activity that infringes the rights of others.
- The project is provided "as is", without warranties of any kind, express or implied. The authors make no guarantees regarding availability, stability, or security.
- Credentials are stored only in the local `data/` directory. Keep them safe and back them up; never expose the service or keep default keys in a public environment.

## License

This project is released under the MIT License. See [LICENSE](LICENSE).

---

**Acknowledgements:**

- Xiaomi MiMo AI Studio for the underlying service
- [GoblinHonest/mimo2api_mimoapi](https://github.com/GoblinHonest/mimo2api_mimoapi) — session-fingerprint continuation design
- [CJackHwang/ds2api](https://github.com/CJackHwang/ds2api) — tool-call format and streaming-sieve design


