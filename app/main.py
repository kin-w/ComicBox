"""应用入口：FastAPI + 静态 Web UI。"""
from __future__ import annotations

import os
import threading

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api, auth, config, db, network, scanner, services


def _warm_network_rules() -> None:
    try:
        network.effective_rules()
        network.preset_rules()
    except Exception:  # noqa: BLE001 预热失败不影响启动
        pass


def create_app() -> FastAPI:
    config.ensure_dirs()
    db.init_db()

    app = FastAPI(title=config.TITLE, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(api.router)

    public_prefixes = ("/static", "/api/session", "/api/login", "/favicon.ico")
    no_store = {"Cache-Control": "no-store, max-age=0"}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if auth.enabled() and not path.startswith(public_prefixes):
            token = request.cookies.get(auth.COOKIE_NAME, "")
            if not auth.valid(token):
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "未登录"}, status_code=401)
                return FileResponse(os.path.join(config.STATIC_DIR, "login.html"), headers=no_store)
        return await call_next(request)

    @app.on_event("startup")
    def startup() -> None:
        # 规则文件解析（上百毫秒）挪到后台线程预热，避免第一次打开网络漫画时干等
        threading.Thread(target=_warm_network_rules, name="warm-net-rules", daemon=True).start()
        if not config.load_settings().get("scanOnStart", True):
            return
        for lib in services.list_libraries():
            try:
                scanner.manager.start(lib["id"])
            except Exception:  # noqa: BLE001
                pass

    if os.path.isdir(config.STATIC_DIR):
        app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(config.STATIC_DIR, "index.html"), headers=no_store)

    @app.get("/login")
    def login_page():
        return FileResponse(os.path.join(config.STATIC_DIR, "login.html"), headers=no_store)

    @app.get("/healthz")
    def healthz():
        """同时检查数据库与数据目录可写，磁盘写满 / 挂载失效时返回 503。"""
        try:
            with db.db() as conn:
                conn.execute("SELECT 1").fetchone()
            probe = os.path.join(config.DATA_DIR, ".health")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
        return {"ok": True}

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=config.HOST,
        port=config.PORT,
        workers=max(1, config.WORKERS),
        log_level="info",
    )
