"""FastAPI entrypoint for the collation migration pre-check + bench refresh."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import bench, db
from .config import settings
from .parsing import RequestParseError, parse_changes
from .precheck import (
    PrecheckConfigError,
    UnknownAccountIds,
    list_unique_indexes,
    run_precheck,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Pre-create the empty bench shell so the first refresh is a pure swap."""
    try:
        await run_in_threadpool(bench.ensure_bench_ready)
    except Exception:  # pragma: no cover - MySQL may not be reachable yet
        logger.warning("could not pre-create the bench table", exc_info=True)
    yield


app = FastAPI(
    title="Account login-name collation pre-check",
    description=(
        "Pre-checks changing login_name collation from utf8mb4_bin to "
        "utf8mb4_0900_ai_ci against MySQL 8 unique indexes. Also maintains a "
        "refreshable stress-test copy of the account table."
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "collation-precheck",
        "docs": "/docs",
        "endpoints": {
            "precheck": "POST /precheck",
            "indexes": "GET /indexes",
            "bench_refresh": "POST /bench/refresh",
            "bench_status": "GET /bench",
            "health": "GET /healthz",
        },
        "example": {
            "changes": [
                {"id": 1003, "login_name": "alice"},
                {"id": 1011, "login_name": "mallory"},
                {"id": 1012, "login_name": "MALLORY"},
            ]
        },
    }


@app.get("/healthz", tags=["meta"])
def healthz() -> JSONResponse:
    try:
        info = db.ping()
    except Exception as exc:  # pragma: no cover - depends on runtime
        return JSONResponse(
            status_code=503,
            content={"status": "db_unavailable", "error": str(exc)},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "db": info},
    )


@app.get("/health", tags=["meta"], include_in_schema=False)
def health_alias() -> JSONResponse:
    return healthz()


@app.get("/indexes", tags=["precheck"])
@app.get("/api/indexes", tags=["precheck"], include_in_schema=False)
def indexes() -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content=list_unique_indexes())
    except PrecheckConfigError as exc:
        return JSONResponse(status_code=503, content={"detail": str(exc)})
    except Exception as exc:
        return JSONResponse(status_code=503, content={"detail": f"database error: {exc}"})


async def _handle_precheck(request: Request) -> JSONResponse:
    raw = await _safe_json(request)
    if isinstance(raw, JSONResponse):
        return raw

    try:
        pairs = parse_changes(raw)
    except RequestParseError as exc:
        body: dict[str, Any] = {"detail": exc.message, "code": "INVALID_REQUEST"}
        if exc.details:
            body.update(exc.details)
        return JSONResponse(status_code=422, content=body)

    try:
        result = await run_in_threadpool(run_precheck, pairs)
    except UnknownAccountIds as exc:
        # Whole batch rejected: no index report is returned.
        return JSONResponse(
            status_code=404,
            content={
                "detail": "One or more submitted primary keys do not exist; entire batch rejected.",
                "code": "UNKNOWN_ACCOUNT_IDS",
                "unknown_ids": exc.unknown_ids,
                "submitted_count": len(pairs),
            },
        )
    except RequestParseError as exc:
        body = {"detail": exc.message, "code": "INVALID_REQUEST"}
        if exc.details:
            body.update(exc.details)
        return JSONResponse(status_code=422, content=body)
    except PrecheckConfigError as exc:
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc), "code": "PRECHECK_UNAVAILABLE"},
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content={"detail": f"precheck failed: {type(exc).__name__}: {exc}"},
        )

    return JSONResponse(status_code=200, content=result)


async def _safe_json(request: Request) -> Any | JSONResponse:
    body = await request.body()  # Starlette caches this; request.json() can reuse it.
    if not body.strip():
        return {}
    try:
        import json

        return json.loads(body.decode("utf-8"))
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"detail": "Request body must be valid JSON", "code": "INVALID_JSON"},
        )


# Primary path plus likely aliases.
app.add_api_route("/precheck", _handle_precheck, methods=["POST"], tags=["precheck"])
app.add_api_route("/api/precheck", _handle_precheck, methods=["POST"], include_in_schema=False)
app.add_api_route(
    "/api/v1/collation-precheck",
    _handle_precheck,
    methods=["POST"],
    tags=["precheck"],
)
app.add_api_route(
    "/accounts/collation-precheck",
    _handle_precheck,
    methods=["POST"],
    include_in_schema=False,
)


# --------------------------------------------------------------------------- #
# Stress-test bench
# --------------------------------------------------------------------------- #


async def _handle_bench_refresh(_: Request) -> JSONResponse:
    # One refresh at a time across processes: the DB-side GET_LOCK is held for
    # the whole operation, so a concurrent call fails fast with 409.
    try:
        result = await run_in_threadpool(bench.refresh_bench)
    except bench.RefreshBusy:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "A bench refresh is already in progress",
                "code": "REFRESH_IN_PROGRESS",
            },
        )
    except bench.RefreshFailed as exc:
        # The previously published bench is untouched; nothing from this
        # attempt can become visible later.
        content = {
            "detail": str(exc),
            "code": "REFRESH_TIMEOUT" if exc.timed_out else "REFRESH_FAILED",
            "stage": exc.stage,
            "timed_out": exc.timed_out,
            "previous_bench_preserved": True,
            "elapsed_ms": exc.elapsed_ms,
        }
        if exc.stage == "publish":
            content["publish_lock_wait_seconds"] = settings.bench_publish_wait_seconds
        return JSONResponse(status_code=503, content=content)
    except bench.BenchConfigError as exc:
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc), "code": "BENCH_UNAVAILABLE"},
        )
    except Exception as exc:  # pragma: no cover - unexpected
        logger.exception("bench refresh crashed")
        return JSONResponse(
            status_code=500,
            content={"detail": f"bench refresh failed: {type(exc).__name__}: {exc}"},
        )
    return JSONResponse(status_code=200, content=result)


@app.get("/bench", tags=["bench"])
def bench_get() -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content=bench.bench_status())
    except bench.BenchConfigError as exc:
        return JSONResponse(status_code=503, content={"detail": str(exc)})
    except Exception as exc:
        return JSONResponse(status_code=503, content={"detail": f"database error: {exc}"})


app.add_api_route(
    "/bench/refresh",
    _handle_bench_refresh,
    methods=["POST"],
    tags=["bench"],
)
app.add_api_route(
    "/api/bench/refresh",
    _handle_bench_refresh,
    methods=["POST"],
    include_in_schema=False,
)
