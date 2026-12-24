from contextlib import asynccontextmanager

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import chat, eval, events, ops, voice
from app.api.webhooks import router as tms_router
from app.db.database import get_connection, init_db
from app.db.demo_seed import seed_demo_if_empty
from app.db.seed import seed_brands
from config.settings import PROJECT_ROOT, settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if settings.demo_seed_enabled():
        seed_demo_if_empty(settings.database_path, settings.demo_seed_db_path)
    seed_brands()
    yield


app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)
app.include_router(tms_router)
app.include_router(eval.router)
app.include_router(chat.router)
app.include_router(ops.router)
app.include_router(events.router)
app.include_router(voice.router)


@app.get("/health")
def health() -> dict:
    with (PROJECT_ROOT / "config/models.yaml").open(encoding="utf-8") as source:
        model_count = len(yaml.safe_load(source)["models"])
    with get_connection() as connection:
        connection.execute("SELECT 1 FROM brand_configs LIMIT 1").fetchone()
    return {"status": "ok", "model_chain_count": model_count, "db_ready": True}


FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"
if (FRONTEND_DIST / "index.html").is_file() and (FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="frontend-assets")


@app.api_route(
    "/{spa_path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
def serve_frontend(spa_path: str, request: Request):
    if spa_path.split("/", 1)[0] in {"api", "health", "assets"}:
        raise HTTPException(404, "Not found")
    if request.method not in {"GET", "HEAD"}:
        raise HTTPException(405, "Method not allowed", headers={"Allow": "GET, HEAD"})
    index = FRONTEND_DIST / "index.html"
    if not index.is_file():
        raise HTTPException(404, "Frontend build not found")
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
