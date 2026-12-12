"""临时预览入口：同一套后端代码 + 新前端包，只给本地验收看效果。

- 端口 8011，只监听 127.0.0.1；
- 复用 /tmp/preview-app/.env（从生产 .env 复制，SCHEDULER_ENABLED 已关）；
- /api/* 走真实后端，其余路径返回 SPA 的 index.html。
"""
from pathlib import Path

from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.main import app

WEB = Path("/tmp/preview-web")


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    if full_path.startswith("api/"):
        return JSONResponse({"code": 40401, "message": "接口或数据不存在", "data": None}, status_code=404)
    target = (WEB / full_path).resolve()
    if full_path and str(target).startswith(str(WEB)) and target.is_file():
        return FileResponse(target)
    return FileResponse(WEB / "index.html")


app.mount("/assets", StaticFiles(directory=str(WEB / "assets")), name="preview-assets")
