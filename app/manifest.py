"""Manifest loading, continuity validation and verified page access."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass

from pydantic import ValidationError

from . import config
from .models import Manifest, ManifestPage, PageFile

OPENED = "opened"
MISSING = "missing"
DIGEST_MISMATCH = "digest_mismatch"
READ_ERROR = "read_error"


class ManifestError(RuntimeError):
    """Raised when a freeze manifest is absent or internally inconsistent."""


@dataclass
class PageState:
    record: ManifestPage
    attempt: str | None = None  # None -> never attempted
    page: PageFile | None = None  # populated only when the page verifies

    @property
    def is_verified(self) -> bool:
        return self.attempt == OPENED and self.page is not None

    def measured_at(self, second: int) -> float | None:
        """Finite measured peak for ``second``, or ``None`` when unusable.

        A page can pass every integrity check and still carry ``NaN`` or
        ``Infinity`` at individual seconds.  Such a value is not a measurement:
        comparing it with the threshold would silently exclude the second
        (``NaN > x`` is false) or confirm an infinite peak.  Those seconds are
        therefore treated as missing measurements and fall back to the page
        bound.  Unverified pages have no usable measurement at all.
        """
        if not self.is_verified or self.page is None:
            return None
        offset = second - self.page.start_sec
        if offset < 0 or offset >= len(self.page.peaks):
            return None
        value = float(self.page.peaks[offset])
        if not math.isfinite(value):
            return None
        return value

    def is_missing_measurement(self, second: int) -> bool:
        """True when the page is verified but this second's value is non-finite."""
        return self.is_verified and self.measured_at(second) is None

    def value_at(self, second: int) -> float:
        """Best available value for ``second``.

        Verified pages return the measured peak for every second whose value
        is finite; only the seconds carrying ``NaN``/``Infinity`` fall back to
        the trusted upper bound.  Anything else (page not opened, missing file,
        digest mismatch, read error) uses the bound for the whole page.
        """
        measured = self.measured_at(second)
        if measured is not None:
            return measured
        return self.record.max_peak


@dataclass
class PierStore:
    pier_id: str
    manifest: Manifest
    pages: list[PageState]

    def page_for_second(self, second: int) -> PageState | None:
        """Binary-search the page covering ``second`` (half-open interval)."""
        lo, hi = 0, len(self.pages)
        while lo < hi:
            mid = (lo + hi) // 2
            rec = self.pages[mid].record
            if second < rec.start_sec:
                hi = mid
            elif second >= rec.end_sec:
                lo = mid + 1
            else:
                return self.pages[mid]
        return None

    def fresh_copy(self) -> "PierStore":
        """Copy with all page-opening attempts reset.

        Freeze manifests are process-wide static data, but page-opening state
        and the budget are scoped to a single query.
        """
        return PierStore(
            pier_id=self.pier_id,
            manifest=self.manifest,
            pages=[PageState(record=state.record) for state in self.pages],
        )

    def open_page(self, state: PageState) -> str:
        """Attempt to open a page.

        Each call is one counted attempt.  Missing files or digest mismatches
        leave the manifest upper bound as the only usable value.
        """
        path = config.page_path(self.pier_id, state.record.file)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            state.attempt = MISSING
            return MISSING
        except OSError:
            state.attempt = READ_ERROR
            return READ_ERROR

        digest = hashlib.sha256(raw).hexdigest()
        if digest != state.record.sha256:
            state.attempt = DIGEST_MISMATCH
            return DIGEST_MISMATCH

        try:
            page = PageFile.model_validate(json.loads(raw.decode("utf-8")))
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            state.attempt = READ_ERROR
            return READ_ERROR

        if (
            page.page_id != state.record.page_id
            or page.start_sec != state.record.start_sec
            or page.end_sec != state.record.end_sec
            or len(page.peaks) != page.seconds
        ):
            state.attempt = DIGEST_MISMATCH
            return DIGEST_MISMATCH

        state.page = page
        state.attempt = OPENED
        return OPENED


def _validate_continuity(manifest: Manifest) -> None:
    if not manifest.pages:
        raise ManifestError(f"pier {manifest.pier_id}: manifest has no pages")
    cursor = manifest.day_start_sec
    for rec in manifest.pages:
        if rec.start_sec != cursor:
            raise ManifestError(
                f"pier {manifest.pier_id}: page {rec.page_id} starts at {rec.start_sec}, "
                f"expected {cursor} (pages must be contiguous and half-open)"
            )
        if rec.end_sec <= rec.start_sec:
            raise ManifestError(f"pier {manifest.pier_id}: page {rec.page_id} has empty range")
        if (rec.end_sec - rec.start_sec) != manifest.page_seconds:
            raise ManifestError(
                f"pier {manifest.pier_id}: page {rec.page_id} length differs from page_seconds"
            )
        cursor = rec.end_sec


def load_pier(pier_id: str) -> PierStore:
    path = config.manifest_path(pier_id)
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise ManifestError(f"pier {pier_id}: manifest not found at {path}") from exc
    try:
        manifest = Manifest.model_validate(json.loads(raw))
    except (ValidationError, ValueError) as exc:
        # Includes non-finite ``max_peak`` bounds: they cannot serve as a
        # trusted fallback, so the whole manifest is rejected at startup
        # rather than silently weakening every decision for that page.
        raise ManifestError(f"pier {pier_id}: invalid manifest at {path}: {exc}") from exc
    _validate_continuity(manifest)
    pages = [PageState(record=rec) for rec in manifest.pages]
    return PierStore(pier_id=pier_id, manifest=manifest, pages=pages)


def load_all() -> dict[str, PierStore]:
    stores: dict[str, PierStore] = {}
    for pier_id in config.PIER_IDS:
        stores[pier_id] = load_pier(pier_id)
    return stores
