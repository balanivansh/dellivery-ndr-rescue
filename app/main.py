from contextlib import asynccontextmanager

import yaml
from fastapi import FastAPI

from app.api import chat, eval, ops
from app.api.webhooks import router as tms_router
from app.db.database import get_connection, init_db
from app.db.seed import seed_brands
from config.settings import PROJECT_ROOT


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    seed_brands()
    yield


app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)
app.include_router(tms_router)
app.include_router(eval.router)
app.include_router(chat.router)
app.include_router(ops.router)


@app.get("/health")
def health() -> dict:
    with (PROJECT_ROOT / "config/models.yaml").open(encoding="utf-8") as source:
        model_count = len(yaml.safe_load(source)["models"])
    with get_connection() as connection:
        connection.execute("SELECT 1 FROM brand_configs LIMIT 1").fetchone()
    return {"status": "ok", "model_chain_count": model_count, "db_ready": True}
