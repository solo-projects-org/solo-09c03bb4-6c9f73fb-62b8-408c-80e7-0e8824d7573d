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
