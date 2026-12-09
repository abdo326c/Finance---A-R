import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
import uvicorn

load_dotenv()

from api import (  # noqa: E402
    admin,
    auth,
    batches,
    bulk,
    d365,
    dashboard,
    explorer,
    fawry_sync,
    lookups,
    operations,
    policies,
    sponsors,
    reconciliation,
    registration,
    reports,
    scholarships,
    statement,
)
from limiter_instance import limiter  # noqa: E402
from request_timing import RequestTimingMiddleware  # noqa: E402
from models import SessionLocal, init_db, seed_default_users, sync_ref_counter  # noqa: E402
from security import is_retryable_db_error, is_write_retryable_db_error  # noqa: E402

logger = logging.getLogger(__name__)

disable_docs = (
    os.getenv("DISABLE_DOCS", "").lower() in ("1", "true", "yes")
    or os.getenv("ENV", "").lower() == "production"
)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    seed_default_users()
    with SessionLocal() as db:
        sync_ref_counter(db)
    yield


app = FastAPI(
    title="Finance A/R API",
    lifespan=lifespan,
    docs_url=None if disable_docs else "/docs",
    redoc_url=None if disable_docs else "/redoc",
    openapi_url=None if disable_docs else "/openapi.json",
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)

# Setup CORS — whitelist actual domains
raw_origins = os.getenv(
    "CORS_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,https://finance-a-r.vercel.app",
)
allowed_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-AR-Client"],
    expose_headers=["Content-Disposition", "Retry-After", "X-DB-Retryable", "Server-Timing", "X-Response-Time"],
)
# Outermost, so its timing covers the whole request (see request_timing.py).
app.add_middleware(RequestTimingMiddleware)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    if is_write_retryable_db_error(exc):
        return JSONResponse(
            status_code=503,
            headers={"X-DB-Retryable": "1", "Retry-After": "1"},
            content={"detail": "Database is temporarily busy. Please retry."},
        )
    if is_retryable_db_error(exc):
        return JSONResponse(
            status_code=503,
            content={"detail": "Database connection timeout. Please retry."},
        )
    return JSONResponse(status_code=500, content={"detail": "Internal server error."})


# Include Routers
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(registration.router, prefix="/api/registration", tags=["registration"])
app.include_router(lookups.router, prefix="/api/lookups", tags=["lookups"])
app.include_router(scholarships.router, prefix="/api/scholarships", tags=["scholarships"])
app.include_router(operations.router, prefix="/api/operations", tags=["operations"])
app.include_router(dashboard.router, prefix="/api/dashboard", tags=["dashboard"])
app.include_router(reports.router, prefix="/api/reports", tags=["reports"])
app.include_router(statement.router, prefix="/api/statement", tags=["statement"])
app.include_router(policies.router, prefix="/api/policies", tags=["policies"])
app.include_router(d365.router, prefix="/api/d365", tags=["d365"])
app.include_router(reconciliation.router, prefix="/api/reconciliation", tags=["reconciliation"])
app.include_router(bulk.router, prefix="/api/bulk", tags=["bulk"])
app.include_router(batches.router, prefix="/api/batches", tags=["batches"])
app.include_router(admin.router, prefix="/api/admin", tags=["admin"])
app.include_router(explorer.router, prefix="/api/explorer", tags=["explorer"])
app.include_router(fawry_sync.router, prefix="/api/fawry-sync", tags=["fawry-sync"])
app.include_router(sponsors.router, prefix="/api/sponsors", tags=["sponsors"])


@app.get("/")
def root():
    return {"message": "Welcome to Finance A/R System API"}


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
