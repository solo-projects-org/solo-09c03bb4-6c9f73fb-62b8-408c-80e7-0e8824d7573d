"""Pydantic models for on-disk data and API responses."""

from __future__ import annotations

import math
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

# ---------------------------------------------------------------------------
# On-disk formats
# ---------------------------------------------------------------------------


class ManifestPage(BaseModel):
    """One entry of a pier's freeze manifest."""

    page_id: str
    file: str
    start_sec: int = Field(..., description="inclusive UTC epoch second")
    end_sec: int = Field(..., description="exclusive UTC epoch second")
    max_peak: float = Field(..., description="trusted upper bound of every peak in the page")
    sha256: str = Field(..., min_length=64, max_length=64)

    @field_validator("sha256")
    @classmethod
    def _sha_hex(cls, value: str) -> str:
        int(value, 16)
        return value.lower()

    @field_validator("max_peak")
    @classmethod
    def _finite_bound(cls, value: float) -> float:
        # The manifest bound is the fallback whenever measured peaks are
        # unusable.  A NaN/infinite bound cannot express a trustworthy upper
        # limit and would make the response itself non-serialisable.
        if not math.isfinite(value):
            raise ValueError("max_peak must be a finite number")
        return value


class Manifest(BaseModel):
    pier_id: str
    day_start_sec: int
    page_seconds: int = Field(..., gt=0)
    pages: list[ManifestPage]


class PageFile(BaseModel):
    """A page file: exactly one peak per covered second."""

    page_id: str
    start_sec: int
    end_sec: int
    unit: str = "mm/s"
    peaks: list[float]

    @property
    def seconds(self) -> int:
        return self.end_sec - self.start_sec


# ---------------------------------------------------------------------------
# API response
# ---------------------------------------------------------------------------


class PageRef(BaseModel):
    pier_id: str
    page_id: str
    start_sec: int
    end_sec: int


class UnverifiedPage(PageRef):
    """A page covering suspect seconds whose measured peaks are not usable."""

    state: Literal["not_attempted", "missing", "digest_mismatch", "read_error"]
    bound_used: float = Field(..., description="trusted manifest bound used in place of peaks")


class MissingMeasurementPage(BaseModel):
    """A verified page that carries non-finite peaks for part of its range."""

    page_id: str
    start_sec: int
    end_sec: int
    bound_used: float = Field(
        ..., description="finite page bound used only for the missing seconds"
    )


class MissingMeasurementInterval(BaseModel):
    """Per-pier merged suspect seconds whose measured value is unusable.

    These are separate from ``UnverifiedPage``: the page itself opened and
    matched its digest, but the individual seconds hold ``NaN``/``Infinity``
    and fall back to the page bound.  They are the segments to re-sample at
    second granularity, whereas unverified pages must be re-archived whole.
    """

    pier_id: str
    start_sec: int = Field(..., description="inclusive")
    end_sec: int = Field(..., description="exclusive")
    pages: list[MissingMeasurementPage] = Field(
        ..., description="verified pages covering this interval"
    )


class PageAttempt(BaseModel):
    """One page-opening attempt. Every attempt counts against the budget."""

    attempt_no: int
    pier_id: str
    page_id: str
    start_sec: int
    end_sec: int
    outcome: Literal["opened", "missing", "digest_mismatch", "read_error"]
    bound_used: float = Field(..., description="value actually available after the attempt")


class CoExceedance(BaseModel):
    second: int
    left_peak: float
    right_peak: float


class TimeInterval(BaseModel):
    start_sec: int = Field(..., description="inclusive")
    end_sec: int = Field(..., description="exclusive")


class SuspectInterval(BaseModel):
    start_sec: int
    end_sec: int
    unverified_pages: list[UnverifiedPage] = Field(
        ..., description="pages covering this interval whose measured peaks are not usable"
    )


class QueryResponse(BaseModel):
    status: Literal["confirmed", "not_happened", "inconclusive"]
    start_sec: int
    end_sec: int
    threshold: float
    page_budget: int
    pages_opened: int = Field(..., description="actual number of page-opening attempts")
    budget_remaining: int
    confirmed: Optional[CoExceedance] = None
    suspect_intervals: list[SuspectInterval] = Field(default_factory=list)
    unverified_pages: list[UnverifiedPage] = Field(default_factory=list)
    missing_measurement_intervals: list[MissingMeasurementInterval] = Field(
        default_factory=list,
        description=(
            "Per-pier merged suspect segments whose verified page holds "
            "NaN/Infinity; reported separately from whole-page unverified data"
        ),
    )
    attempts: list[PageAttempt] = Field(default_factory=list)
    note: str = ""
