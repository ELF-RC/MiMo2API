"""Mimo2API Python版本 - 主程序入口"""

# ── 自包含引导：先把 libs/（纯 Python 内嵌依赖）加入 sys.path，再 import 任何第三方库 ──
# （否则 import uvicorn/fastapi 时 libs/ 尚未进路径，会报“模块不存在”）
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "libs"))

import os
import time as _time
import uvicorn
import json as _json
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pathlib import Path

# 日志系统先行初始化（data/logs/ 按日期分文件 + 控制台），后续模块日志都能落盘
from app.logging_setup import setup_logging, get_logger
setup_logging()
logger = get_logger("main")

from app.routes import router, _do_discover
from app.config import config_manager


# ── 生命周期（FastAPI 推荐的 lifespan，替代已弃用的 on_event("startup"））──
@asynccontextmanager
async def lifespan(_app: FastAPI):
    """启动：预探测模型 + 后台清理过期会话；关闭：无额外动作。"""
    try:
        await _do_discover()
        logger.info("✅ 模型预探测完成")
    except Exception as e:
        logger.warning("⚠️ 模型预探测失败（不影响服务）: %s", e)

    # 后台清理过期会话（避免风控）
    logger.info("[启动] 后台清理过期会话...")
    import threading
    threading.Thread(target=_cleanup_old_sessions, daemon=True).start()

    yield


# 创建FastAPI应用
app = FastAPI(
    title="Mimo2API",
    description="将小米 Mimo AI 转换为 OpenAI 兼容 API（Chat / Responses）",
    version="2.7.0",
    lifespan=lifespan,
)

# 添加CORS中间件
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── 全量 HTTP 请求日志：每个请求一行（端点/状态/耗时）──
# 查询串只记 key 不记 value（防敏感参数入日志）；body 级参数由各端点详录。
@app.middleware("http")
async def _log_http_requests(request: Request, call_next):
    t0 = _time.monotonic()
    qkeys = ",".join(k for k in request.query_params.keys())
    path = request.url.path + (f"?{qkeys}" if qkeys else "")
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        logger.exception("[请求] %s %s 处理异常", request.method, path)
        raise
    dur_ms = (_time.monotonic() - t0) * 1000
    logger.info("[请求] %s %s → %s %.0fms client=%s",
                request.method, path, status, dur_ms,
                request.client.host if request.client else "?")
    return response

# ── OpenAI 格式错误处理：/v1/* 返回 {"error":{message,type,param,code}} ──
def _openai_error(status: int, message: str, err_type: str = None, param=None, code=None, headers=None) -> JSONResponse:
    t = err_type or {
        400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
        404: "not_found_error", 429: "rate_limit_error", 500: "server_error",
        502: "server_error", 503: "server_error",
    }.get(status, "invalid_request_error")
    return JSONResponse(status_code=status, content={"error": {
        "message": message, "type": t, "param": param, "code": code,
    }}, headers=headers)

def _is_api_path(path: str) -> bool:
    return path.startswith("/v1/") or path in ("/v1/messages", "/v1/responses")

@app.exception_handler(HTTPException)
async def _openai_http_exc(request: Request, exc):
    # 必须透传 exc.headers：HTTPBasic 的 401 依赖 `WWW-Authenticate: Basic` 头
    # 触发浏览器登录弹窗；此前这里丢掉 headers，浏览器只看到裸 JSON
    # {"detail":"Not authenticated"} 而不会弹登录框。
    headers = getattr(exc, "headers", None)
    if not _is_api_path(request.url.path):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=headers)
    d = exc.detail
    if isinstance(d, dict) and isinstance(d.get("error"), dict):
        err = dict(d["error"])
        err.setdefault("type", None); err.setdefault("param", None); err.setdefault("code", None)
        return JSONResponse(status_code=exc.status_code, content={"error": err}, headers=headers)
    msg = d if isinstance(d, str) else _json.dumps(d, ensure_ascii=False)
    return _openai_error(exc.status_code, msg, headers=headers)

@app.exception_handler(RequestValidationError)
async def _openai_validation_exc(request: Request, exc):
    if not _is_api_path(request.url.path):
        return JSONResponse(status_code=422, content={"detail": exc.errors()})
    msg = "; ".join(f"{'.'.join(str(x) for x in e.get('loc', []))}: {e.get('msg')}" for e in exc.errors()[:5])
    return _openai_error(400, msg or "invalid request", "invalid_request_error")

@app.exception_handler(Exception)
async def _openai_generic_exc(request: Request, exc):
    logger.exception("[请求] %s %s 未处理异常: %s", request.method, request.url.path, exc)
    if not _is_api_path(request.url.path):
        return JSONResponse(status_code=500, content={"detail": str(exc)})
    return _openai_error(500, f"internal error: {exc}", "server_error")

def _cleanup_old_sessions():
    """后台清理过期会话，每个删除间隔带随机抖动（拟人化，避免机器式批量删除）。"""
    import time, asyncio
    async def _run():
        try:
            from app.session_store import get_expired_sessions, remove_session
            from app.mimo_client import MimoClient
            from app.config import config_manager
            from app.humanize import cleanup_gap, is_cooling
            expired = get_expired_sessions()
            if not expired:
                return
            logger.info("[Cleanup] Found %d expired sessions, deleting with human-like delays...", len(expired))
            by_account = {}
            for account_label, conv_id, model, days_ago in expired:
                by_account.setdefault(account_label, []).append((conv_id, days_ago))
            deleted = 0
            for account_label, conv_items in by_account.items():
                acc = None
                for a in config_manager.config.mimo_accounts:
                    if a.user_id == account_label:
                        acc = a
                        break
                if not acc:
                    continue
                if is_cooling(acc):
                    logger.warning("[Cleanup] account=%s 处于风控冷却期，跳过删除", account_label)
                    continue
                client = MimoClient(acc)
                for conv_id, days_ago in conv_items:
                    try:
                        if await client.delete_conversations([conv_id]):
                            remove_session(account_label, conv_id)
                            deleted += 1
                            logger.info("[Cleanup] Deleted: %s... (%sd old)", conv_id[:12], days_ago)
                    except Exception:
                        pass
                    time.sleep(cleanup_gap())
            logger.info("[Cleanup] Done: %d/%d", deleted, len(expired))
        except Exception as e:
            logger.error("[Cleanup] Failed: %s", e)
    asyncio.run(_run())


# 注册路由
app.include_router(router)

# 静态文件目录
web_dir = Path(__file__).parent / "web"

# 管理页面由 routes.py 中的 router 处理（/ 和 /admin）


def main():
    """主函数"""
    # 获取端口配置
    port = int(os.getenv("PORT", "8080"))
    host = os.getenv("HOST", "0.0.0.0")

    print(f"""
╔══════════════════════════════════════════════════════════╗
║                    Mimo2API Python                       ║
║          将小米 Mimo AI 转换为 OpenAI 兼容 API           ║
╚══════════════════════════════════════════════════════════╝

🚀 服务器启动中...
📍 地址: http://{host}:{port}
📊 管理界面: http://{host}:{port}
📡 API端点: http://{host}:{port}/v1/chat/completions
📖 API文档: http://{host}:{port}/docs

配置信息:
  - API Keys: {len(config_manager.config.api_keys.split(','))} 个
  - Mimo账号: {len(config_manager.config.mimo_accounts)} 个
  - 日志文件: {os.path.join('data', 'logs', 'mimo2api.log')}

按 Ctrl+C 停止服务器
""")

    # 启动服务器
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info"
    )


if __name__ == "__main__":
    main()
