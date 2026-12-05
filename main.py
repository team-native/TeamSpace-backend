import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import api_router
from app.core.config import settings
from app.db.session import Base, SessionLocal, engine
from app.models.bank import BankImport, BankSyncRun  # noqa: F401
from app.models.content_view import ContentView  # noqa: F401
from app.models.resource import Resource  # noqa: F401
from app.models.user import User  # noqa: F401
from app.services.anonymity import anonymize_legacy_content
from app.services.notice_schedule import publish_due_notices, scheduled_notice_worker
from app.services.rules_seed import seed_rules


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        anonymize_legacy_content(db)
        seed_rules(db)
        projects = db.query(Resource).filter(Resource.resource_type == "project").all()
        users = db.query(User).all()
        by_name: dict[str, list[User]] = {}
        for user in users:
            by_name.setdefault(user.name, []).append(user)
        changed = False
        for project in projects:
            data = dict(project.payload or {})
            if data.get("pmId") is None and data.get("pm"):
                matches = by_name.get(str(data["pm"]).strip(), [])
                if len(matches) == 1:
                    data["pmId"] = matches[0].id
                    project.payload = data
                    changed = True
        if changed:
            db.commit()
    await asyncio.to_thread(publish_due_notices)
    notice_worker = asyncio.create_task(scheduled_notice_worker())
    try:
        yield
    finally:
        notice_worker.cancel()
        with suppress(asyncio.CancelledError):
            await notice_worker


app = FastAPI(
    title=settings.app_name,
    version="0.2.0",
    lifespan=lifespan,
    docs_url="/api-docs",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_base_url, "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(api_router)


@app.get("/health", tags=["health"])
def health_check() -> dict:
    return {
        "status": "healthy",
        "message": "The application is running smoothly.",
        "code": 200,
    }
