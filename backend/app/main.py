import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import airplay as api_airplay
from .api import auth as api_auth
from .api import dlna as api_dlna
from .api import settings as api_settings
from .api import speakers as api_speakers
from .api import system as api_system
from .api import xiaomi as api_xiaomi
from .logbuf import install as install_logbuf
from .state import Runtime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
install_logbuf()
log = logging.getLogger("miair")

WEB_DIR = Path(__file__).resolve().parents[2] / "web"


@asynccontextmanager
async def lifespan(app: FastAPI):
    rt = Runtime()
    app.state.rt = rt
    await rt.startup()
    log.info("miair-new 已就绪，网页端口 %s，段文件端口 %s，DLNA 端口 %s",
             rt.cfg.port, rt.cfg.stream_port, rt.cfg.dlna_port)
    log.info("音频输出模型: 完整 MP3 文件（每段 ≤%ss / %s），不是 wav/mp3 直播流 —— "
             "音箱不会遇到「无长度、永不结束」的流",
             rt.cfg.chunk_seconds, rt.cfg.mp3_bitrate)
    try:
        yield
    finally:
        await rt.shutdown()


app = FastAPI(title="miair-new", version="0.2.0", lifespan=lifespan,
              docs_url="/api/docs", openapi_url="/api/openapi.json")

app.include_router(api_auth.router)
app.include_router(api_xiaomi.router)
app.include_router(api_speakers.router)
app.include_router(api_airplay.router)
app.include_router(api_dlna.router)
app.include_router(api_settings.router)
app.include_router(api_system.router)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.exception("未处理异常 %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": f"服务器异常: {exc}"})


@app.get("/api/health")
async def health():
    return {"ok": True, "version": app.version}


if WEB_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(WEB_DIR)), name="assets")


@app.get("/")
async def index():
    file = WEB_DIR / "index.html"
    if not file.exists():
        return JSONResponse({"detail": "web 目录缺失"}, status_code=500)
    return FileResponse(file, headers={"Cache-Control": "no-cache"})


def _preflight() -> None:
    """启动前把「管理员账号」这件事说清楚，别扔一串 traceback 给用户看。

    数据库里已经有账号就直接放行：环境变量只在建库那一次有效，
    之后改账号密码走网页，改 .env 既不会覆盖也不会把人锁在外面。
    """
    import sqlite3

    from .config import CONFIG

    cfg = CONFIG
    cfg.ensure_dirs()
    has_users = False
    if cfg.db_path.exists():
        try:
            with sqlite3.connect(str(cfg.db_path)) as conn:
                row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
                has_users = bool(row and row[0])
        except sqlite3.Error:
            has_users = False
    error = cfg.admin_error(has_users=has_users)
    if error:
        log.error("启动中止 —— %s", error)
        raise SystemExit(2)


def main() -> int:
    import uvicorn

    from .config import CONFIG

    _preflight()
    uvicorn.run("app.main:app", host="0.0.0.0", port=CONFIG.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
