"""FastAPI application exposing the pier co-exceedance query."""

from __future__ import annotations

import math
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query

from . import engine, manifest
from .models import QueryResponse

# Loaded once at startup: manifests are static frozen data.
_stores: dict[str, manifest.PierStore] = {}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _stores.update(manifest.load_all())
    yield


app = FastAPI(
    title="Bridge Pier Co-exceedance Verifier",
    version="1.0.0",
    description=(
        "Checks whether two bridge piers exceeded a peak-vibration threshold "
        "in the same UTC second, using freeze-manifested local page files and "
        "a bounded number of page-opening attempts."
    ),
    lifespan=lifespan,
)


@app.get("/health", tags=["ops"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get(
    "/query",
    response_model=QueryResponse,
    tags=["query"],
    summary="Verify same-second co-exceedance over a half-open UTC second window",
)
def query(
    start_sec: int = Query(..., description="inclusive UTC epoch second"),
    end_sec: int = Query(..., description="exclusive UTC epoch second"),
    threshold: float = Query(..., gt=0, description="peak threshold; exceedance means peak > threshold"),
    page_budget: int = Query(..., ge=1, description="maximum number of page-opening attempts"),
) -> QueryResponse:
    if end_sec <= start_sec:
        raise HTTPException(status_code=400, detail="end_sec must be greater than start_sec")

    # ``gt=0`` alone lets ``Infinity`` (and ``1e400``) through; a non-finite
    # threshold would be echoed as an invalid JSON number.  It also makes
    # "exceeds the threshold" meaningless, so reject it outright.
    if not math.isfinite(threshold):
        raise HTTPException(status_code=422, detail="threshold must be a finite number")

    # The manifests describe one frozen day per pier; reject windows that the
    # contiguous page coverage cannot answer rather than inventing values.
    for pier_id, store in _stores.items():
        first = store.pages[0].record
        last = store.pages[-1].record
        if start_sec < first.start_sec or end_sec > last.end_sec:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"window [{start_sec}, {end_sec}) is not fully covered by pier "
                    f"{pier_id} pages [{first.start_sec}, {last.end_sec})"
                ),
            )

    return engine.run_query(
        _stores,
        start_sec=start_sec,
        end_sec=end_sec,
        threshold=threshold,
        page_budget=page_budget,
    )
