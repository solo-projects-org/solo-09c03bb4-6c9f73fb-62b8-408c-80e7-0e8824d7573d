"""Budgeted verification of same-second co-exceedance across two piers.

Decision rules (per second ``t`` inside the half-open query window):

* a *measured* peak exists only when the covering page has been opened, its
  SHA-256 matched the freeze manifest, and the value at that second is finite;
* a verified page's ``NaN``/``Infinity`` seconds are *missing measurements*:
  only those seconds fall back to the page's trusted ``max_peak`` bound, the
  rest of the page keeps its measured peaks;
* an unverified page (missing file, digest mismatch, read error, not opened)
  uses its trusted bound for all of its seconds;
* co-exceedance is *confirmed* when both piers have finite measured peaks ``> t``;
* it is *ruled out* when either pier's measured value or bound in use is ``<= t``;
* otherwise the second stays *suspect*.

Each page-opening attempt (success, missing file or digest mismatch alike)
costs one unit of the page budget.  The loop keeps opening pages that cover
suspect seconds until the question is settled or the budget is exhausted.
"""

from __future__ import annotations

from dataclasses import dataclass

from .manifest import PierStore
from .models import (
    CoExceedance,
    MissingMeasurementInterval,
    MissingMeasurementPage,
    PageAttempt,
    QueryResponse,
    SuspectInterval,
    TimeInterval,
    UnverifiedPage,
)

# Manifest attempt outcomes that leave only the trusted bound usable.
_UNUSABLE_OUTCOMES = {"missing", "digest_mismatch", "read_error"}

CONFIRMED = "confirmed"
NOT_HAPPENED = "not_happened"
INCONCLUSIVE = "inconclusive"


@dataclass
class _SecondState:
    left_measured: float | None
    right_measured: float | None
    left_available: float
    right_available: float

    def is_confirmed(self, threshold: float) -> bool:
        return (
            self.left_measured is not None
            and self.right_measured is not None
            and self.left_measured > threshold
            and self.right_measured > threshold
        )

    def is_suspect(self, threshold: float) -> bool:
        return self.left_available > threshold and self.right_available > threshold


def _merge_seconds(seconds: list[int]) -> list[TimeInterval]:
    """Merge a sorted list of seconds into half-open contiguous intervals."""
    intervals: list[TimeInterval] = []
    for sec in seconds:
        if intervals and sec == intervals[-1].end_sec:
            intervals[-1].end_sec = sec + 1
        else:
            intervals.append(TimeInterval(start_sec=sec, end_sec=sec + 1))
    return intervals


def run_query(
    stores: dict[str, PierStore],
    start_sec: int,
    end_sec: int,
    threshold: float,
    page_budget: int,
) -> QueryResponse:
    # Page-opening attempts and the budget are scoped to this query only;
    # the static freeze manifests stay shared and read-only.
    stores = {pier_id: store.fresh_copy() for pier_id, store in stores.items()}
    left_store = stores["left"]
    right_store = stores["right"]
    attempts: list[PageAttempt] = []
    budget_left = page_budget

    def snapshot(second: int) -> _SecondState:
        left_page = left_store.page_for_second(second)
        right_page = right_store.page_for_second(second)
        # Manifest pages continuously cover the whole day, so both exist.
        # ``measured_at`` returns ``None`` for unverified pages and for
        # NaN/Infinity seconds on verified pages; only finite measurements
        # may ever confirm or exclude a second.
        left_measured = left_page.measured_at(second) if left_page is not None else None
        right_measured = right_page.measured_at(second) if right_page is not None else None
        return _SecondState(
            left_measured=left_measured,
            right_measured=right_measured,
            left_available=left_page.value_at(second),
            right_available=right_page.value_at(second),
        )

    def earliest_confirmation() -> CoExceedance | None:
        for second in range(start_sec, end_sec):
            state = snapshot(second)
            if state.is_confirmed(threshold):
                return CoExceedance(
                    second=second,
                    left_peak=state.left_measured,
                    right_peak=state.right_measured,
                )
        return None

    def suspect_seconds() -> list[int]:
        return [
            second
            for second in range(start_sec, end_sec)
            if snapshot(second).is_suspect(threshold)
        ]

    def next_candidate(suspects: list[int]):
        """Pick the unattempted page covering the earliest suspect second.

        Pages on both piers are considered together; the pier whose page is
        cheaper to disprove is simply whichever comes first at that second.
        """
        for second in suspects:
            for store in (left_store, right_store):
                page_state = store.page_for_second(second)
                if page_state is not None and page_state.attempt is None:
                    return store, page_state, second
        return None

    # ------------------------------------------------------------------
    # Budgeted verification loop
    # ------------------------------------------------------------------
    while budget_left > 0:
        confirmed = earliest_confirmation()
        if confirmed is not None:
            return _build_response(
                CONFIRMED, stores, start_sec, end_sec, threshold, page_budget,
                page_budget - budget_left, budget_left, attempts,
                confirmed=confirmed,
                note="Both piers have measured peaks above the threshold at this second.",
            )

        suspects = suspect_seconds()
        if not suspects:
            return _build_response(
                NOT_HAPPENED, stores, start_sec, end_sec, threshold, page_budget,
                page_budget - budget_left, budget_left, attempts,
                note=("Every second in the window is ruled out: at least one pier's "
                      "measured peak or trusted page bound is at or below the threshold."),
            )

        candidate = next_candidate(suspects)
        if candidate is None:
            # Suspect seconds remain but every covering page has been tried;
            # missing/mismatched pages leave only bounds, so no more evidence
            # can be collected even with budget to spare.
            break

        store, page_state, _anchor = candidate
        outcome = store.open_page(page_state)
        budget_left -= 1
        rec = page_state.record
        attempts.append(
            PageAttempt(
                attempt_no=len(attempts) + 1,
                pier_id=store.pier_id,
                page_id=rec.page_id,
                start_sec=rec.start_sec,
                end_sec=rec.end_sec,
                outcome=outcome,
                bound_used=page_state.value_at(rec.start_sec),
            )
        )

    # Budget exhausted (or no openable page left).  Final classification.
    confirmed = earliest_confirmation()
    if confirmed is not None:
        return _build_response(
            CONFIRMED, stores, start_sec, end_sec, threshold, page_budget,
            page_budget - budget_left, budget_left, attempts, confirmed=confirmed,
            note="Both piers have measured peaks above the threshold at this second.",
        )

    suspects = suspect_seconds()
    if not suspects:
        return _build_response(
            NOT_HAPPENED, stores, start_sec, end_sec, threshold, page_budget,
            page_budget - budget_left, budget_left, attempts,
            note=("Every second in the window is ruled out: at least one pier's "
                  "measured peak or trusted page bound is at or below the threshold."),
        )

    return _build_response(
        INCONCLUSIVE, stores, start_sec, end_sec, threshold, page_budget,
        page_budget - budget_left, budget_left, attempts,
        suspects=suspects,
        note=("Evidence is insufficient. Suspect seconds may still be co-exceedances; "
              "their unverified pages could not all be opened within the budget."),
    )


def _missing_measurement_intervals(
    stores: dict[str, PierStore], suspects: list[int]
) -> list[MissingMeasurementInterval]:
    """Per-pier merge of suspect seconds whose measurement is non-finite.

    Only verified pages can appear here: the whole page passed its digest, but
    some seconds hold ``NaN``/``Infinity`` and fall back to that page's bound.
    These segments need second-level re-sampling, unlike whole unverified
    pages which need re-archiving, so they are reported separately.
    """
    result: list[MissingMeasurementInterval] = []
    for pier_id, store in stores.items():
        missing_seconds: list[int] = []
        for second in suspects:
            page_state = store.page_for_second(second)
            if page_state is not None and page_state.is_missing_measurement(second):
                missing_seconds.append(second)
        for interval in _merge_seconds(missing_seconds):
            pages: dict[str, MissingMeasurementPage] = {}
            for second in range(interval.start_sec, interval.end_sec):
                page_state = store.page_for_second(second)
                if page_state is None:
                    continue
                pages[page_state.record.page_id] = MissingMeasurementPage(
                    page_id=page_state.record.page_id,
                    start_sec=page_state.record.start_sec,
                    end_sec=page_state.record.end_sec,
                    bound_used=page_state.record.max_peak,
                )
            result.append(
                MissingMeasurementInterval(
                    pier_id=pier_id,
                    start_sec=interval.start_sec,
                    end_sec=interval.end_sec,
                    pages=list(pages.values()),
                )
            )
    return result


def _build_response(
    status: str,
    stores: dict[str, PierStore],
    start_sec: int,
    end_sec: int,
    threshold: float,
    page_budget: int,
    pages_opened: int,
    budget_remaining: int,
    attempts: list[PageAttempt],
    *,
    confirmed: CoExceedance | None = None,
    suspects: list[int] | None = None,
    note: str = "",
) -> QueryResponse:
    suspect_intervals: list[SuspectInterval] = []
    unverified: dict[tuple[str, str], UnverifiedPage] = {}

    if suspects:
        for interval in _merge_seconds(suspects):
            page_refs: list[UnverifiedPage] = []
            for pier_id, store in stores.items():
                for second in range(interval.start_sec, interval.end_sec):
                    page_state = store.page_for_second(second)
                    if page_state is None or page_state.is_verified:
                        continue
                    key = (pier_id, page_state.record.page_id)
                    if key not in unverified:
                        state_name = (
                            "not_attempted" if page_state.attempt is None else page_state.attempt
                        )
                        ref = UnverifiedPage(
                            pier_id=pier_id,
                            page_id=page_state.record.page_id,
                            start_sec=page_state.record.start_sec,
                            end_sec=page_state.record.end_sec,
                            state=state_name,
                            bound_used=page_state.record.max_peak,
                        )
                        unverified[key] = ref
                        page_refs.append(ref)
            suspect_intervals.append(
                SuspectInterval(
                    start_sec=interval.start_sec,
                    end_sec=interval.end_sec,
                    unverified_pages=page_refs,
                )
            )

    return QueryResponse(
        status=status,
        start_sec=start_sec,
        end_sec=end_sec,
        threshold=threshold,
        page_budget=page_budget,
        pages_opened=pages_opened,
        budget_remaining=budget_remaining,
        confirmed=confirmed,
        suspect_intervals=suspect_intervals,
        unverified_pages=list(unverified.values()),
        missing_measurement_intervals=_missing_measurement_intervals(stores, suspects or []),
        attempts=attempts,
        note=note,
    )
