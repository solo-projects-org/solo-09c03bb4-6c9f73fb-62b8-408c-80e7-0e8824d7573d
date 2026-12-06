"""End-to-end tests against the FastAPI app and the verification engine."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.generate_data import DAY_START, PAGE_SECONDS, generate  # noqa: E402


@pytest.fixture(scope="session")
def data_directory(tmp_path_factory) -> Path:
    directory = tmp_path_factory.mktemp("pierdata")
    generate(directory)
    return directory


@pytest.fixture()
def client(data_directory, monkeypatch) -> TestClient:
    monkeypatch.setenv("DATA_DIR", str(data_directory))
    # Import after DATA_DIR is set; reload modules so startup reads the temp data.
    for name in list(sys.modules):
        if name.startswith("app."):
            del sys.modules[name]
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


WINDOW_FULL_HOUR_0 = (DAY_START, DAY_START + PAGE_SECONDS)
WINDOW_HOUR_5 = (DAY_START + 5 * PAGE_SECONDS, DAY_START + 6 * PAGE_SECONDS)
THRESHOLD = 5.0


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_confirmed_coexceedance_at_1800(client):
    start, end = WINDOW_FULL_HOUR_0
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 10},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "confirmed"
    assert body["confirmed"]["second"] == DAY_START + 1800
    assert body["confirmed"]["left_peak"] == 7.5
    assert body["confirmed"]["right_peak"] == 6.5
    # Both page-0 files must be opened to confirm; each attempt is counted.
    assert body["pages_opened"] == 2
    assert body["budget_remaining"] == 8
    assert {a["pier_id"] for a in body["attempts"]} == {"left", "right"}
    assert all(a["outcome"] == "opened" for a in body["attempts"])


def test_not_happened_with_zero_opens_when_bounds_rule_it_out(client):
    # Hour 2 has no events: bounds are 3.5 < threshold 5 on both piers.
    start = DAY_START + 2 * PAGE_SECONDS
    end = start + PAGE_SECONDS
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 5},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_happened"
    assert body["pages_opened"] == 0
    assert body["budget_remaining"] == 5
    assert body["suspect_intervals"] == []


def test_inconclusive_lists_suspects_and_unverified_pages(client):
    # Hour 5: both bounds are 10 -> every second initially suspect.  A budget
    # of 1 only opens one page, leaving the other pier's page unverified.
    start, end = WINDOW_HOUR_5
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 1},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "inconclusive"
    assert body["pages_opened"] == 1
    assert body["budget_remaining"] == 0
    # After one open, left-005's measured peaks rule out every second except
    # its own high peaks at offsets 5-6; right-005 (bound 10) is unverified.
    interval = body["suspect_intervals"][0]
    assert interval["start_sec"] == start + 5
    assert interval["end_sec"] == start + 7
    unverified_ids = {(p["pier_id"], p["page_id"]): p["state"]
                      for p in interval["unverified_pages"]}
    assert unverified_ids == {("right", "page_005"): "not_attempted"}
    assert all(p["pier_id"] in ("left", "right") for p in body["unverified_pages"])


def test_tampered_page_falls_back_to_bound_and_blocks_confirmation(client):
    # With enough budget every covering page is attempted, but right-005's
    # digest mismatch means its measured peaks are never trustworthy.
    start, end = WINDOW_HOUR_5
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 10},
    )
    body = response.json()
    assert body["pages_opened"] == 2
    outcomes = {(a["pier_id"], a["page_id"]): a["outcome"] for a in body["attempts"]}
    assert outcomes[("left", "page_005")] == "opened"
    assert outcomes[("right", "page_005")] == "digest_mismatch"
    # The tampered page contributes its bound (10.0), not measured values.
    tampered = next(a for a in body["attempts"] if a["outcome"] == "digest_mismatch")
    assert tampered["bound_used"] == 10.0
    assert body["status"] == "inconclusive"
    # It is also surfaced as an unverified page covering the suspect interval.
    all_unverified = {(p["pier_id"], p["page_id"]): p["state"]
                      for p in body["unverified_pages"]}
    assert all_unverified[("right", "page_005")] == "digest_mismatch"


def test_missing_page_is_counted_and_uses_bound(client):
    # Hour 6: right-006 file is missing.  left-006 opens with a high peak at
    # offset 10, so the engine must also attempt right-006; the missing page
    # falls back to its manifest bound (10.0) and the second stays suspect.
    start = DAY_START + 6 * PAGE_SECONDS
    end = start + PAGE_SECONDS
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 10},
    )
    body = response.json()
    outcomes = {(a["pier_id"], a["page_id"]): a["outcome"] for a in body["attempts"]}
    assert outcomes[("right", "page_006")] == "missing"
    assert outcomes[("left", "page_006")] == "opened"
    assert body["pages_opened"] == 2
    missing = next(a for a in body["attempts"] if a["outcome"] == "missing")
    assert missing["bound_used"] == 10.0
    assert body["status"] == "inconclusive"
    # The missing page is reported among the unverified pages, bound attached.
    interval = body["suspect_intervals"][0]
    assert interval["start_sec"] == start + 10 and interval["end_sec"] == start + 11
    right_ref = next(
        p for p in interval["unverified_pages"]
        if (p["pier_id"], p["page_id"]) == ("right", "page_006")
    )
    assert right_ref["state"] == "missing"
    assert right_ref["bound_used"] == 10.0
    # No openable page remains, yet budget is left: loop terminates correctly.
    assert body["budget_remaining"] == 8


def test_budget_never_exceeded_across_windows(client):
    # Hours 5 and 6: four high/missing pages exist; cap attempts at 3.
    start = DAY_START + 5 * PAGE_SECONDS
    end = DAY_START + 7 * PAGE_SECONDS
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 3},
    )
    body = response.json()
    assert body["pages_opened"] == 3
    assert body["budget_remaining"] == 0
    assert body["status"] == "inconclusive"


def test_invalid_window_rejected(client):
    start, _ = WINDOW_FULL_HOUR_0
    response = client.get(
        "/query",
        params={"start_sec": start + 10, "end_sec": start, "threshold": THRESHOLD, "page_budget": 1},
    )
    assert response.status_code == 400


def test_out_of_coverage_rejected(client):
    start, end = WINDOW_FULL_HOUR_0
    response = client.get(
        "/query",
        params={"start_sec": start - 1, "end_sec": end, "threshold": THRESHOLD, "page_budget": 1},
    )
    assert response.status_code == 422


def test_budget_must_be_positive(client):
    start, end = WINDOW_FULL_HOUR_0
    response = client.get(
        "/query",
        params={"start_sec": start, "end_sec": end, "threshold": THRESHOLD, "page_budget": 0},
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Non-finite peak values: NaN / +Infinity / -Infinity on verified pages.
# ---------------------------------------------------------------------------

WINDOW_HOUR_7 = (DAY_START + 7 * PAGE_SECONDS, DAY_START + 8 * PAGE_SECONDS)
WINDOW_HOUR_8 = (DAY_START + 8 * PAGE_SECONDS, DAY_START + 9 * PAGE_SECONDS)
WINDOW_HOUR_9 = (DAY_START + 9 * PAGE_SECONDS, DAY_START + 10 * PAGE_SECONDS)


def _query(client, start, end, budget=10, threshold=THRESHOLD):
    return client.get(
        "/query",
        params={
            "start_sec": start,
            "end_sec": end,
            "threshold": threshold,
            "page_budget": budget,
        },
    )


def test_nan_is_missing_measurement_not_a_ruling_out(client):
    # hour 7: left page_007 verifies (digest OK) but offset 20 is NaN, while
    # right measures 7.2 there.  The old code compared NaN > 5 (false) and
    # silently treated the second as ruled out.  It must stay suspect and be
    # reported as a per-pier missing-measurement segment using page bound 10.
    start, end = WINDOW_HOUR_7
    response = _query(client, start, end)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "inconclusive"
    assert body["confirmed"] is None
    assert body["pages_opened"] == 2
    assert body["budget_remaining"] == 8
    outcomes = {(a["pier_id"], a["page_id"]): a["outcome"] for a in body["attempts"]}
    assert outcomes == {("left", "page_007"): "opened", ("right", "page_007"): "opened"}

    assert len(body["suspect_intervals"]) == 1
    interval = body["suspect_intervals"][0]
    assert interval["start_sec"] == start + 20
    assert interval["end_sec"] == start + 21

    missing = body["missing_measurement_intervals"]
    assert len(missing) == 1
    assert missing[0]["pier_id"] == "left"
    assert missing[0]["start_sec"] == start + 20
    assert missing[0]["end_sec"] == start + 21
    assert missing[0]["pages"] == [
        {
            "page_id": "page_007",
            "start_sec": start,
            "end_sec": end,
            "bound_used": 10.0,
        }
    ]
    # The page itself is verified, so it is NOT listed as a whole-page gap.
    assert body["unverified_pages"] == []


def test_nan_second_is_absent_from_attempt_bound_but_attempt_stays_finite(client):
    # left page_007 offset 0 is NaN and both bounds start at 10, so this page
    # is the first attempt.  The attempt row must carry the finite bound in
    # use (10.0), never the raw NaN.
    start, _ = WINDOW_HOUR_7
    body = _query(client, start, start + PAGE_SECONDS).json()
    left = next(
        a for a in body["attempts"]
        if (a["pier_id"], a["page_id"]) == ("left", "page_007")
    )
    assert left["outcome"] == "opened"
    assert left["bound_used"] == 10.0
    assert body["status"] == "inconclusive"


def test_non_finite_threshold_rejected(client):
    start, end = WINDOW_FULL_HOUR_0
    for threshold in ("Infinity", "inf", "1e400", "nan"):
        response = client.get(
            "/query",
            params={
                "start_sec": start,
                "end_sec": end,
                "threshold": threshold,
                "page_budget": 1,
            },
        )
        assert response.status_code == 422, threshold


def test_infinity_never_confirms_but_finite_neighbour_seconds_do(client):
    # hour 8: left page_008 verifies with +Infinity at offset 30 and a finite
    # 8.8 at offset 31; right measures 9.9 / 8.9.  Infinity must never be a
    # measured confirmation, so the earliest confirmed second is 31, using
    # only the finite measured peaks.  Offset 30 is not reported as missing
    # because a confirmed second ends the query before suspects are listed.
    start, _ = WINDOW_HOUR_8
    body = _query(client, start, start + PAGE_SECONDS).json()
    assert body["status"] == "confirmed"
    assert body["confirmed"]["second"] == start + 31
    assert body["confirmed"]["left_peak"] == 8.8
    assert body["confirmed"]["right_peak"] == 8.9
    assert body["pages_opened"] == 2


def test_single_second_infinite_is_never_confirmed(client):
    # Query exactly the Infinity second: it is a missing measurement, so the
    # window is inconclusive with left's bound (10) and finite right 9.9.
    start, _ = WINDOW_HOUR_8
    body = _query(client, start + 30, start + 31).json()
    assert body["status"] == "inconclusive"
    assert body["confirmed"] is None
    assert body["pages_opened"] == 2
    missing = body["missing_measurement_intervals"]
    assert {m["pier_id"] for m in missing} == {"left"}
    assert missing[0]["start_sec"] == start + 30
    assert missing[0]["end_sec"] == start + 31


def test_low_bound_still_rules_out_nan_and_negative_infinity(client):
    # hour 9: left page_009 holds NaN / -Infinity at offsets 40/41, but its
    # trusted bound is 3.5 <= 5.  The seconds are ruled out from the manifest
    # bound alone, so zero pages are opened and nothing is listed.
    start, end = WINDOW_HOUR_9
    body = _query(client, start, end).json()
    assert body["status"] == "not_happened"
    assert body["pages_opened"] == 0
    assert body["budget_remaining"] == 10
    assert body["missing_measurement_intervals"] == []
    assert body["suspect_intervals"] == []
    assert body["unverified_pages"] == []


def test_missing_pages_and_missing_measurements_are_listed_separately(client):
    # Across hours 5-9 the response must keep whole-page gaps (page_005 /
    # page_006 / page_007's unopened mates) in ``unverified_pages`` and the
    # NaN/Infinity seconds in ``missing_measurement_intervals``, never mixing
    # the two lists.  Use a budget too small to finish, then a budget that
    # exhausts every attempt; both must stay separated.
    start = DAY_START + 5 * PAGE_SECONDS
    end = DAY_START + 10 * PAGE_SECONDS
    body = _query(client, start, end, budget=6).json()
    assert body["status"] == "inconclusive"
    assert body["budget_remaining"] == 0
    for ref in body["unverified_pages"]:
        assert ref["state"] in {"not_attempted", "missing", "digest_mismatch", "read_error"}
        assert ref["state"] != "opened"
    for seg in body["missing_measurement_intervals"]:
        # Only verified pages can produce per-second gaps.
        assert seg["pier_id"] in {"left", "right"}
        assert seg["start_sec"] < seg["end_sec"]
        for page in seg["pages"]:
            assert page["bound_used"] == 10.0
            assert (page["start_sec"], page["end_sec"]) != (0, 0)



# ---------------------------------------------------------------------------
# Whole-day query and per-second semantics.
# ---------------------------------------------------------------------------

WINDOW_WHOLE_DAY = (DAY_START, DAY_START + 24 * PAGE_SECONDS)


def test_whole_day_query_keeps_same_rules_and_budget(client):
    # The whole-day query must use the same attempt loop: a threshold above
    # every measured peak leaves one NaN second suspect after 7 attempts, and
    # the remaining budget is still reported (not expanded per-day).
    start, end = WINDOW_WHOLE_DAY
    body = _query(client, start, end, budget=10, threshold=9.5).json()
    assert body["status"] == "inconclusive"
    assert body["pages_opened"] == 7
    assert body["budget_remaining"] == 3
    # Only the left NaN second (page_008 offset 30) is a missing measurement.
    missing = body["missing_measurement_intervals"]
    assert len(missing) == 1
    assert missing[0]["pier_id"] == "left"
    assert missing[0]["start_sec"] == start + 8 * PAGE_SECONDS + 30
    assert missing[0]["end_sec"] == start + 8 * PAGE_SECONDS + 31
    # Whole-page gaps are kept in their own list.
    assert body["unverified_pages"] == []
    suspects = body["suspect_intervals"]
    assert len(suspects) == 1
    assert suspects[0]["unverified_pages"] == []


def test_whole_day_budget_still_bounded(client):
    start, end = WINDOW_WHOLE_DAY
    body = _query(client, start, end, budget=3, threshold=9.5).json()
    assert body["pages_opened"] == 3
    assert body["budget_remaining"] == 0
    assert body["status"] == "inconclusive"


def test_missing_measurement_uses_only_page_bound_for_that_second(client):
    # Window [offset 29, offset 31) covers the normal second 29 and the
    # Infinity second 30.  Left's measured peak at 29 rules the normal second
    # out, while only the missing second 30 stays suspect and uses left's
    # page bound 10.0.  That is exactly "bound for the missing second only".
    start, _ = WINDOW_HOUR_8
    body = _query(client, start + 29, start + 31).json()
    assert body["status"] == "inconclusive"
    assert body["confirmed"] is None
    assert body["pages_opened"] == 2
    suspects = body["suspect_intervals"]
    assert len(suspects) == 1
    assert suspects[0]["start_sec"] == start + 30
    assert suspects[0]["end_sec"] == start + 31
    missing = body["missing_measurement_intervals"]
    assert len(missing) == 1
    assert missing[0]["pier_id"] == "left"
    assert (missing[0]["start_sec"], missing[0]["end_sec"]) == (start + 30, start + 31)
    assert missing[0]["pages"][0]["bound_used"] == 10.0
    # Widening the window by one second reaches the finite confirmed second.
    body = _query(client, start + 29, start + 32).json()
    assert body["status"] == "confirmed"
    assert body["confirmed"]["second"] == start + 31
    assert body["confirmed"]["left_peak"] == 8.8
    assert body["confirmed"]["right_peak"] == 8.9
