"""Join raw UKRDC treatment records onto the prevalence row-level comparison.

Loads the mismatches written by prevalence_compare_row_level.py and, for
those patients, joins every treatment record returned by query_krt_prevalent
so each mismatch can be reviewed against the raw records it came from.
"""

import datetime as dt
from pathlib import Path

import pandas as pd
from dotenv import dotenv_values
from sqlalchemy.orm import Session

from ukrdc_stats.cohorts.query import query_krt_prevalent
from ukrdc_stats.exceptions import EmptyCohortError
from ukrdc_stats.utils.database import get_sessionmaker

LIVE_FACILITIES = [
    "RQR13",
    "RAE05",
    "RCB55",
    "RF201",
]

SERVER = "ukrdc_live"
PREVAlENCE_QUARTER = 120
PREVALENCE_POINT = dt.datetime(2024, 12, 31)  # TODO: calculate from quarter
FILE_INPUT = Path(".do_not_commit/prevalence_mismatches.csv")
FILE_OUTPUT = Path(".do_not_commit/prevalence_raw_to_rowlevel.csv")

config = dotenv_values(".env")
KEYPATH = config.get("UKRDC_STATS_KEYPATH")


def query_raw_prevalent(
    session: Session, facilities: list[str], prevalence_point: dt.datetime
) -> pd.DataFrame:
    """All raw KRT treatment records across facilities at the prevalence point."""
    cohorts = []
    for facility in facilities:
        try:
            cohorts.append(query_krt_prevalent(session, facility, prevalence_point))
        except EmptyCohortError:
            continue
    return pd.concat(cohorts, ignore_index=True) if cohorts else pd.DataFrame()


def main() -> None:
    if not KEYPATH:
        raise RuntimeError(
            "Missing UKRDC_STATS_KEYPATH. Set it in your environment or in a .env file."
        )

    # load output from prevalence_compare_row_level
    mismatches = pd.read_csv(FILE_INPUT, dtype=str)

    with get_sessionmaker(SERVER, keypath=KEYPATH, caching=False)() as session:
        # query krt prevalent for the same facilities and prevalence point
        raw = query_raw_prevalent(session, LIVE_FACILITIES, PREVALENCE_POINT)

    if raw.empty:
        raise EmptyCohortError("No prevalent KRT records found across facilities")

    # filter to the mismatched patients only
    raw = raw[raw["ukrdcid"].isin(mismatches["ukrdcid"])]

    # join the raw records onto the input, one row per treatment record
    input_cols = [
        "ukrdcid",
        "centre_code",
        "dialtplt",
        "rrno",
        "nhs_no",
        "centre",
        "trt",
        "match_category",
    ]
    joined = mismatches[input_cols].merge(raw, on="ukrdcid", how="left").sort_values(
        ["ukrdcid", "fromtime"]
    )

    # output
    joined.to_csv(FILE_OUTPUT, index=False)

    missing = mismatches[~mismatches["ukrdcid"].isin(raw["ukrdcid"])]
    print(f"Mismatch patients: {len(mismatches)}")
    print(f"Raw treatment records joined: {len(joined)}")
    print(f"Patients with no raw record: {len(missing)}")


if __name__ == "__main__":
    main()