"""Check current Tableau release extracts against the previous release, row by row.

The previous release is loaded from the portal extracts, then rebuilt
equivalently from the live database so the two can be compared.
"""

import datetime as dt
from pathlib import Path
from typing import TypedDict

import pandas as pd
from dotenv import dotenv_values
from sqlalchemy.orm import Session, sessionmaker

from ukrdc_stats.cohorts.base import ckd_prevalent, krt_incident, krt_prevalent
from ukrdc_stats.exceptions import EmptyCohortError
from ukrdc_stats.labellers.demographics import ethnicity, relative_age, sex
from ukrdc_stats.labellers.geography import adult_paed, imd
from ukrdc_stats.utils.data import aggregate_data
from ukrdc_stats.utils.database import get_sessionmaker

CKD_DATA_PATH = Path(
    r"K:\Internal work\Portal\UKRDC\CKD\Sep 2026 release\ckd_demog_ukrdc_live_2024.csv"
)
KRT_DATA_PATH = Path(
    r"K:\Internal work\Portal\UKRDC\KRT demog\Sep 2026 release\krt_demog_ukrdc_live_2024.csv"  # noqa: E501
)


config = dotenv_values(".env")
KEYPATH = config.get("UKRDC_STATS_KEYPATH")
SERVER = "ukrdc_live"
DEBUG = False
# variables of the previous extract this script reproduces; anything else
# (vascular access, HD sessions, imddecile) is left out of the comparison
INCLUDED_VARIABLES = ["KRT type", "Age", "Clinic Type", "Ethnicity", "Sex"]


def _session(server: str) -> sessionmaker[Session]:
    """Cached sessionmaker for a server, failing early on missing config."""
    if not KEYPATH:
        raise RuntimeError(
            "Missing UKRDC_STATS_KEYPATH. Set it in your environment or in a .env file."
        )
    return get_sessionmaker(server, keypath=KEYPATH, caching=False)


def _uniques(data: pd.DataFrame, column: str) -> list[str] | None:
    """Sorted unique values of a column, or None if the column is absent."""
    if column not in data.columns:
        return None
    # key=str so mixed-type columns still sort
    return sorted(data[column].dropna().unique().tolist(), key=str)


class LoadedExtract(TypedDict):
    """A loaded previous release extract and its summarised contents."""

    dataframe: pd.DataFrame
    file: Path
    centres: list[str]
    quarters: list[tuple[int, int]]
    variables: dict[str, list[str]]


def load_input(file_path: Path) -> LoadedExtract:
    """Load a previous release extract and print a summary of its contents."""
    data = pd.read_csv(file_path)

    centre_column = "centre_code" if "centre_code" in data.columns else "centre"
    if DEBUG:
        # tiny slice for a fast end-to-end debug run
        data = data[
            (data["variable2"] == "Sex")
            & (data["centre_code"] == "RQR13")
            & (data["year"] == 2026)
            & (data["quarter"] == 2)
        ]
    else:
        data = data[data["variable2"].isin(INCLUDED_VARIABLES)]

    # unique [year, quarter] pairs as integers, e.g. (2024, 3)
    quarters = sorted(
        {
            (int(year), int(quarter))
            for year, quarter in data[["year", "quarter"]]
            .dropna()
            .itertuples(index=False)
        }
    )
    quarter_labels = [f"{year} Q{quarter}" for year, quarter in quarters]

    centres = _uniques(data, centre_column)
    if centres is None:
        raise ValueError(f"No centre column found in {file_path}")
    variables = _variable_structure(data)

    print(
        f"file = {file_path.name}\n"
        f"centre_list = {centres}\n"
        f"quarters = {quarter_labels}\n"
        f"variable = {_uniques(data, 'variable')}\n"
        f"variable2 = {_uniques(data, 'variable2')}\n"
        f"dialtplt = {_uniques(data, 'dialtplt')}"
    )

    return {
        "dataframe": data,
        "file": file_path,
        "centres": centres,
        "quarters": quarters,
        "variables": variables,
    }


def _variable_structure(data: pd.DataFrame) -> dict[str, list[str]]:
    """Distinct (variable, variable2) pairs from the extract, grouped by variable2."""
    if "variable" not in data.columns or "variable2" not in data.columns:
        return {}
    variables: dict[str, list[str]] = {}
    for variable, variable2 in (
        data[["variable", "variable2"]]
        .dropna()
        .drop_duplicates()
        .itertuples(index=False)
    ):
        variables.setdefault(variable2, []).append(variable)
    return {
        variable2: sorted(values, key=str)
        for variable2, values in sorted(variables.items(), key=lambda kv: str(kv[0]))
    }


def _quarter_dates(year: int, quarter: int) -> tuple[dt.datetime, dt.datetime]:
    """Quarter start and inclusive end dates, as in the extract scripts."""
    quarter_start = dt.datetime(year, quarter * 3 - 2, 1)
    if quarter < 4:
        quarter_end = dt.datetime(year, quarter * 3 + 1, 1) - dt.timedelta(days=1)
    else:
        quarter_end = dt.datetime(year, 12, 31)
    return quarter_start, quarter_end


def _concat_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Concatenate frames, leaving out empty frames and all-NA columns.

    Excluding them first keeps the result dtypes explicit and avoids pandas'
    FutureWarning about empty or all-NA concat entries.
    """
    usable = [frame.dropna(axis=1, how="all") for frame in frames if not frame.empty]
    return pd.concat(usable, ignore_index=True) if usable else pd.DataFrame()


def extract_equivalent_ckd(
    centres: list[str], quarters: list[tuple[int, int]]
) -> pd.DataFrame:
    """Extract the CKD prevalent cohort for the given centres and quarters.

    Returns the cohort-wide frame; labelling and aggregation happen in
    ckd_label_and_aggregate. Mirrors
    scripts/example_extracts/extract_ckd_demog.py.
    """
    reports = []
    with _session(SERVER)() as session:
        for year, quarter in quarters:
            _, quarter_end = _quarter_dates(year, quarter)
            print(f"calculating {year} Q{quarter}")

            for centre in centres:
                # carriage return keeps progress on one line per quarter
                print(f"calculating {centre:<10}", end="\r")
                try:
                    report = ckd_prevalent(
                        session, centre, quarter_end, egfr_mode="last"
                    )
                except EmptyCohortError:
                    print(f"Empty cohort for {centre} {year} Q{quarter}")
                    continue
                except ValueError as e:
                    print(f"Skipping {centre} {year} Q{quarter}: {e}")
                    continue

                reports.append(report.assign(year=year, quarter=quarter))
            print()  # end the progress line before the next quarter header

    return _concat_frames(reports)


def _extract_krt_centre(
    session: Session, centre: str, year: int, quarter: int
) -> list[pd.DataFrame]:
    """Incident and prevalent KRT cohorts for one centre and quarter.

    A centre may have no incident or no prevalent patients, in which case
    that cohort is left out. Each frame carries its year, quarter and age_ref.
    """
    quarter_start, quarter_end = _quarter_dates(year, quarter)

    reports = []
    try:
        incident = krt_incident(session, centre, quarter_end, quarter_start)
        # assign returns a copy, avoiding SettingWithCopyWarning
        reports.append(
            incident.assign(
                incidprev="Incident",
                year=year,
                quarter=quarter,
                age_ref=quarter_end,
            )
        )
    except EmptyCohortError:
        print(f"Empty Incident cohort for {centre} {year} Q{quarter}")

    try:
        prevalent = krt_prevalent(session, centre, quarter_end)
        reports.append(
            prevalent.assign(
                incidprev="Prevalent",
                year=year,
                quarter=quarter,
                age_ref=quarter_end,
            )
        )
    except EmptyCohortError:
        print(f"Empty Prevalent cohort for {centre} {year} Q{quarter}")

    return reports


def extract_equivalent_krt(
    centres: list[str], quarters: list[tuple[int, int]]
) -> pd.DataFrame:
    """Extract the incident KRT cohort for the given centres and quarters.

    Returns the cohort-wide frame; labelling and aggregation happen in
    krt_label_and_aggregate. Mirrors
    scripts/example_extracts/extract_incident_krt_careplanning.py. Each
    row carries age_ref (its quarter end) so relative_age can age the
    union of quarters correctly.
    """
    reports = []
    with _session(SERVER)() as session:
        for year, quarter in quarters:
            print(f"calculating {year} Q{quarter}")
            for centre in centres:
                reports.extend(_extract_krt_centre(session, centre, year, quarter))

    return _concat_frames(reports)


def ckd_label_and_aggregate(
    variables: dict[str, list[str]], ckd_dataframe: pd.DataFrame
) -> pd.DataFrame:
    """Label and aggregate the CKD cohort to match the previous extract.

    `variables` is the {variable: [variable2]} structure from the previous
    extract. Each known variable is labelled where the cohort does not
    already carry it and aggregated over; anything left over raises so new
    variables in future releases are noticed.
    """
    remaining = {name.lower(): name for name in variables}
    column_variables = [
        "centre_code",
        "satellite_code",
        "clinictype_dup",
        "adult_paed",
        "year",
        "quarter",
    ]

    ckd_dataframe = ckd_dataframe.assign(clinictype_dup=ckd_dataframe["clinictype"])
    row_variables = []
    # cohort column -> previous extract's variable2 name, e.g. sex -> "Sex"
    attribute_names = {}

    with _session(SERVER)() as session:
        # clinic type is both a partition column (clinictype_dup -> dialtplt)
        # and a row attribute in the previous extract
        if "clinic type" in remaining:
            row_variables.append("clinictype")
            attribute_names["clinictype"] = remaining.pop("clinic type")

        if "ethnicity" in remaining:
            ckd_dataframe = ethnicity(ckd_dataframe, session)
            row_variables.append("ethnicity")
            attribute_names["ethnicity"] = remaining.pop("ethnicity")

        imd_key = "imddecile" if "imddecile" in remaining else "imd"
        if imd_key in remaining:
            ckd_dataframe = imd(session, ckd_dataframe)
            row_variables.append("imddecile")
            attribute_names["imddecile"] = remaining.pop(imd_key)

        # sex and age are already labelled by ckd_prevalent
        for name in ("sex", "age"):
            if name in remaining:
                row_variables.append(name)
                attribute_names[name] = remaining.pop(name)

    if remaining:
        raise ValueError(f"Unsupported variables: {sorted(remaining.values())}")

    output = aggregate_data(
        cohort_wide=ckd_dataframe,
        column_attributes=column_variables,
        row_attributes=row_variables,
    )
    output["attribute"] = output["attribute"].replace(attribute_names)
    return output.rename(
        columns={"clinictype_dup": "dialtplt", "adult_paed": "adultpaed"}
    )


def _rolling_year_map(quarters: list[tuple[int, int]]) -> dict[tuple[int, int], int]:
    """Map each quarter to its rolling year: the most recent four are year 1."""
    return {
        quarter: (len(quarters) - 1 - index) // 4 + 1
        for index, quarter in enumerate(quarters)
    }


# KRT extract age bands differ from the standard UKRR labels
KRT_AGE_BINS = {
    "bins": [0, 18, 35, 55, 75, 150],
    "labels": ["Under 18", "18-34", "35-54", "55-74", ">=75"],
}

# cohort dialtplt codes -> previous extract's KRT type/dialtplt labels
DIALTPLT_MAP = {"TX": "Transplant", "HHD": "HD"}


def krt_label_and_aggregate(
    variables: dict[str, list[str]], krt_dataframe: pd.DataFrame
) -> pd.DataFrame:
    """Label and aggregate the incident KRT cohort to match the previous extract.

    Mirrors ckd_label_and_aggregate. The previous extract's variable2 names
    are Age, Ethnicity, KRT type and Sex; 'KRT type' uses the dialtplt
    partition/row-attribute trick, and assessmentoutcome, rolling_year and
    adultpaed are column attributes produced by labellers/derivation here.
    """
    remaining = {name.lower(): name for name in variables}
    column_variables = [
        "centre_code",
        "satellite_code",
        "adult_paed",
        "incidprev",
        "dialtplt_dup",
        "year",
        "quarter",
    ]
    row_variables = []
    attribute_names = {}

    with _session(SERVER)() as session:
        # recode dialtplt to the previous extract's labels before the dup
        dialtplt = krt_dataframe["dialtplt"].replace(DIALTPLT_MAP)
        krt_dataframe = krt_dataframe.assign(dialtplt=dialtplt, dialtplt_dup=dialtplt)

        # 'KRT type' is a row attribute in the previous extract; dialtplt_dup
        # stays the partition column
        if "krt type" in remaining:
            row_variables.append("dialtplt")
            attribute_names["dialtplt"] = remaining.pop("krt type")

        if "age" in remaining:
            krt_dataframe = relative_age(
                krt_dataframe, column="age_ref", bins=KRT_AGE_BINS, session=session
            )
            krt_dataframe["age"] = krt_dataframe["age"].astype(object).fillna("Missing")
            row_variables.append("age")
            attribute_names["age"] = remaining.pop("age")

        if "ethnicity" in remaining:
            krt_dataframe = ethnicity(krt_dataframe, session)
            row_variables.append("ethnicity")
            attribute_names["ethnicity"] = remaining.pop("ethnicity")

        if "sex" in remaining:
            krt_dataframe = sex(krt_dataframe, session=session)
            row_variables.append("sex")
            attribute_names["sex"] = remaining.pop("sex")

        imd_key = "imddecile" if "imddecile" in remaining else "imd"
        if imd_key in remaining:
            krt_dataframe = imd(session, krt_dataframe)
            row_variables.append("imddecile")
            attribute_names["imddecile"] = remaining.pop(imd_key)

        krt_dataframe = adult_paed(session, krt_dataframe)

    if remaining:
        raise ValueError(f"Unsupported variables: {sorted(remaining.values())}")

    quarters = sorted(
        set(zip(krt_dataframe["year"], krt_dataframe["quarter"], strict=True))
    )
    rolling_years = _rolling_year_map(quarters)
    krt_dataframe = krt_dataframe.assign(
        rolling_year=[
            rolling_years[(year, quarter)]
            for year, quarter in zip(
                krt_dataframe["year"], krt_dataframe["quarter"], strict=True
            )
        ]
    )

    output = aggregate_data(
        cohort_wide=krt_dataframe,
        column_attributes=column_variables,
        row_attributes=row_variables,
    )
    output["attribute"] = output["attribute"].replace(attribute_names)
    return output.rename(
        columns={"dialtplt_dup": "dialtplt", "adult_paed": "adultpaed"}
    )


def compare_counts(previous: pd.DataFrame, current: pd.DataFrame) -> pd.DataFrame:
    """Join previous and current extracts on their key columns.

    Aligns the current extract's attribute/variable/count columns to the
    previous extract's variable2/variable/value names, outer joins on the
    current extract's columns (all of which should exist in previous) and
    adds match category, count difference and percent difference columns.
    """
    previous_count = next(
        (column for column in ("value", "count") if column in previous.columns),
        None,
    )

    if previous_count is None:
        raise ValueError(
            "No count column ('value' or 'count') in previous extract: "
            f"{list(previous.columns)}"
        )

    current = current.rename(
        columns={"attribute": "variable2", "count": previous_count}
    )
    # every current column should exist in previous; extra previous columns
    # are just additional labels and stay out of the join
    key_columns = [column for column in current.columns if column != previous_count]
    comparison = previous.merge(
        current,
        on=key_columns,
        how="outer",
        suffixes=("_previous", "_current"),
        indicator=True,
    )

    comparison["count_previous"] = comparison[f"{previous_count}_previous"].fillna(0)
    comparison["count_current"] = comparison[f"{previous_count}_current"].fillna(0)
    comparison["match_category"] = comparison["_merge"].map(
        {"both": "both", "left_only": "previous_only", "right_only": "current_only"}
    )
    comparison["count_diff"] = (
        comparison["count_current"] - comparison["count_previous"]
    )
    comparison["pct_diff"] = (
        comparison["count_diff"] / comparison["count_previous"] * 100
    ).where(comparison["count_previous"] != 0)

    return comparison.drop(
        columns=[f"{previous_count}_previous", f"{previous_count}_current", "_merge"]
    )


# a row is interesting when both extracts have more than 10 patients and
# they differ by more than 10%
SIGNIFICANT_COUNT = 10
SIGNIFICANT_PCT = 10


def _as_pct(part: int, whole: int) -> str:
    """Format part/whole as a percentage, or empty when whole is zero."""
    return f" ({part / whole * 100:.1f}%)" if whole else ""


def report_discrepancies(
    label: str, previous: pd.DataFrame, current: pd.DataFrame
) -> pd.DataFrame:
    """Compare previous and current extracts, print discrepancies, return comparison.

    Rows in both extracts with at least SIGNIFICANT_COUNT patients on both
    sides and a difference over SIGNIFICANT_PCT percent are significant;
    their first ten (largest difference first) are printed. The returned
    comparison is sorted the same way so the workbook is too.
    """
    comparison = compare_counts(previous, current)
    comparison = comparison.sort_values(
        "pct_diff",
        ascending=False,
        key=lambda series: series.abs().fillna(float("inf")),
    )

    significant = comparison.loc[
        (comparison["match_category"] == "both")
        & (comparison["count_previous"] > SIGNIFICANT_COUNT)
        & (comparison["count_current"] > SIGNIFICANT_COUNT)
        & (comparison["pct_diff"].abs() > SIGNIFICANT_PCT)
    ]
    in_both = comparison["match_category"] == "both"
    in_both_count = in_both.sum()
    agreeing = in_both_count - len(significant)

    print(f"[{label}] rows previous={len(previous)}")
    print(
        f"[{label}] rows current={len(current)}"
        f"{_as_pct(len(current), len(previous))} of previous"
    )
    print(
        f"[{label}] in both, agreeing (<= {SIGNIFICANT_PCT}% or "
        f"<= {SIGNIFICANT_COUNT} patients): {agreeing}"
        f"{_as_pct(agreeing, in_both_count)}"
    )
    print(
        f"[{label}] significant discrepancies: {len(significant)}"
        f"{_as_pct(len(significant), in_both_count)}"
    )
    print(significant.head(10))

    return comparison


def write_comparison(
    ckd_comparison: pd.DataFrame, krt_comparison: pd.DataFrame, output_path: Path
) -> None:
    """Write both comparisons to one workbook, one sheet per extract."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        ckd_comparison.to_excel(writer, sheet_name="CKD", index=False)
        krt_comparison.to_excel(writer, sheet_name="KRT", index=False)
    print(f"wrote comparison to {output_path}")


def main() -> None:
    """Run the row-level comparison for the CKD and KRT extracts."""
    # load previous extracts for row level comparison with fresh extracts
    ckd_previous_extract = load_input(CKD_DATA_PATH)
    centres = ckd_previous_extract["centres"]
    quarters = ckd_previous_extract["quarters"]

    ckd_current_extract = extract_equivalent_ckd(centres, quarters)
    ckd_current_aggregated = ckd_label_and_aggregate(
        ckd_previous_extract["variables"], ckd_current_extract
    )

    ckd_comparison = report_discrepancies(
        "ckd", ckd_previous_extract["dataframe"], ckd_current_aggregated
    )

    # repeat the same workflow for krt
    krt_previous_extract = load_input(KRT_DATA_PATH)
    krt_current_extract = extract_equivalent_krt(
        krt_previous_extract["centres"], krt_previous_extract["quarters"]
    )
    krt_current_aggregated = krt_label_and_aggregate(
        krt_previous_extract["variables"], krt_current_extract
    )
    krt_comparison = report_discrepancies(
        "krt", krt_previous_extract["dataframe"], krt_current_aggregated
    )

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    write_comparison(
        ckd_comparison,
        krt_comparison,
        Path(".do_not_commit") / f"tableau_row_comparison_{stamp}.xlsx",
    )


if __name__ == "__main__":
    main()
