"""Generate one frozen day of local page files for the two simulated piers.

Output layout (under --out, default ./data)::

    <out>/left/manifest.json, page_000.json ...
    <out>/right/manifest.json, page_000.json ...

Injected scenarios (deterministic, fixed seed):

* second 1800 (00:30 UTC): a *confirmed* co-exceedance once both page 0
  files are opened (left 7.5 mm/s, right 6.5 mm/s, threshold 5);
* page left-005 / right-005 cover [18000, 21600): right-005's digest in the
  manifest is deliberately wrong (tampered page), both pages carry high
  peaks around 18005 -> inconclusive suspects unless both pages are opened,
  in which case right stays bound-only and the second remains suspect;
* right-006 file is missing -> bound-only, creates suspect seconds;
* page 007: left has ``NaN`` at offset 20 while right measures 7.2 -> the
  later pages pass SHA-256, yet only the NaN second is a missing measurement
  (bound 10) and it can never become a confirmation;
* page 008: left has ``Infinity`` at offset 30 while right measures 9.9,
  and both measure ~8.8 at offset 31 -> offset 30 is missing (never an
  infinite confirmation), offset 31 is a genuine confirmed co-exceedance;
* page 009: left has ``NaN`` / ``-Infinity`` at offsets 40/41 but its bound
  is 3.5, right measures 8.0/8.1 -> the bound in use rules those seconds out
  without opening any page;
* every other page has measured peaks well below 3 and a bound of 3.5, so
  those hours are ruled out purely from the manifest bounds (zero opens).

Re-running the script regenerates identical bytes (idempotent).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
from pathlib import Path

DAY_START = 1796112000  # 2026-12-06T00:00:00Z
PAGE_SECONDS = 3600
PAGES_PER_DAY = 24
BOUND_LOW = 3.5
BOUND_HIGH = 10.0
SEED = 20261206

# High-event pages: page_id -> {seconds-offset-within-page: peak}.  Bounds on
# these pages are BOUND_HIGH because their peaks legitimately reach that range.
LEFT_EVENTS: dict[str, dict[int, float]] = {
    "page_000": {1800: 7.5},        # absolute second DAY_START + 1800 (00:30 UTC)
    "page_005": {5: 8.2, 6: 6.4},   # absolute seconds 18005, 18006
    "page_006": {10: 7.2},          # stays suspect so the missing right-006 must be tried
    "page_008": {31: 8.8},          # finite; offset 30 carries Infinity instead
}
RIGHT_EVENTS: dict[str, dict[int, float]] = {
    "page_000": {1800: 6.5},
    "page_005": {5: 7.1},  # digest of this file will be frozen incorrectly
    "page_006": {10: 7.8},  # absolute second 21610; file removed after freezing
    "page_007": {20: 7.2},
    "page_008": {30: 9.9, 31: 8.9},
    "page_009": {40: 8.0, 41: 8.1},
}

# Non-finite values written into otherwise valid pages (digest frozen on the
# bytes as written).  These are per-second data-quality gaps, not tampering.
NON_FINITE_VALUES: dict[str, dict[str, dict[int, float]]] = {
    "left": {
        # Offset 0 is deliberately non-finite too: with both bounds at 10 the
        # engine opens this page first, and its attempt record must still
        # report the finite bound actually in use (not NaN).
        "page_007": {0: math.nan, 20: math.nan},
        "page_008": {30: math.inf},
        "page_009": {40: math.nan, 41: -math.inf},
    },
}

# The trusted bound must still be finite and meaningful.  These pages keep a
# low bound even though a non-finite sentinel sits on a single second.
BOUND_OVERRIDES: dict[tuple[str, str], float] = {
    ("left", "page_007"): BOUND_HIGH,  # a real event might hide behind the gap
    ("left", "page_008"): BOUND_HIGH,
    ("left", "page_009"): BOUND_LOW,   # bound proves nothing can exceed the threshold
}

# Pier id -> page files to delete after the manifest is written.
MISSING_PAGES = {"right": {"page_006"}}
# Pier id -> page ids whose manifest digest is recorded wrong.
TAMPERED_PAGES = {"right": {"page_005"}}


def _peaks_for(
    page_index: int,
    events: dict[str, dict[int, float]],
    non_finite: dict[int, float] | None = None,
) -> list[float]:
    rng = random.Random(SEED + page_index)
    page_id = f"page_{page_index:03d}"
    peaks = [round(rng.uniform(0.2, 2.8), 3) for _ in range(PAGE_SECONDS)]
    for offset, value in events.get(page_id, {}).items():
        peaks[offset] = value
    # Non-finite sentinels are applied last so they always survive.
    for offset, value in (non_finite or {}).get(page_id, {}).items():
        peaks[offset] = value
    return peaks


def _write_json(path: Path, payload: dict) -> bytes:
    # ``allow_nan=False`` would reject the injected sentinels; Python emits
    # bare ``NaN`` / ``Infinity`` tokens, which the page loader tolerates.
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    path.write_bytes(raw + b"\n")
    return raw + b"\n"


def generate(out_dir: Path) -> None:
    pier_events = {"left": LEFT_EVENTS, "right": RIGHT_EVENTS}
    for pier_id, events in pier_events.items():
        pier_directory = out_dir / pier_id
        pier_directory.mkdir(parents=True, exist_ok=True)
        manifest_entries = []
        non_finite = NON_FINITE_VALUES.get(pier_id, {})

        for index in range(PAGES_PER_DAY):
            page_id = f"page_{index:03d}"
            start = DAY_START + index * PAGE_SECONDS
            end = start + PAGE_SECONDS
            payload = {
                "page_id": page_id,
                "start_sec": start,
                "end_sec": end,
                "unit": "mm/s",
                "peaks": _peaks_for(index, events, non_finite),
            }
            file_name = f"{page_id}.json"
            raw = _write_json(pier_directory / file_name, payload)
            digest = hashlib.sha256(raw).hexdigest()
            if page_id in TAMPERED_PAGES.get(pier_id, set()):
                # Freeze a digest that does not match the bytes on disk.
                digest = "0" * 64
            max_peak = BOUND_OVERRIDES.get(
                (pier_id, page_id),
                BOUND_HIGH if events.get(page_id) else BOUND_LOW,
            )
            manifest_entries.append(
                {
                    "page_id": page_id,
                    "file": file_name,
                    "start_sec": start,
                    "end_sec": end,
                    "max_peak": max_peak,
                    "sha256": digest,
                }
            )

        manifest_payload = {
            "pier_id": pier_id,
            "day_start_sec": DAY_START,
            "page_seconds": PAGE_SECONDS,
            "pages": manifest_entries,
        }
        _write_json(pier_directory / "manifest.json", manifest_payload)

        for page_id in MISSING_PAGES.get(pier_id, set()):
            (pier_directory / f"{page_id}.json").unlink()

    print(f"generated frozen day under {out_dir} for piers: {', '.join(pier_events)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "data")
    args = parser.parse_args()
    generate(args.out.resolve())


if __name__ == "__main__":
    main()
