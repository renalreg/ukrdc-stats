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
from ukrdc_stats.labellers.clinical import pre_start_careplanning
from ukrdc_stats.labellers.demographics import ethnicity, relative_age, sex
from ukrdc_stats.labellers.geography import adult_paed, imd
from ukrdc_stats.utils.data import aggregate_data
from ukrdc_stats.utils.database import get_sessionmaker

CKD_DATA_PATH = Path(
    r"K:\Internal work\Portal\UKRDC\CKD\Sep 2026 release\ckd_demog_ukrdc_live_2024.csv"
)
#KRT_DATA_PATH = Path(
#    r"K:\Internal work\Portal\UKRDC\KRT care planSning\Sep 2026 release\krt_care_planning_ukrdc_live_2024.csv"  # noqa: E501
#)

KRT_DATA_PATH = Path(
    r"K:\Internal work\Portal\UKRDC\KRT demog\Sep 2026 release\krt_demog_ukrdc_live_2024.csv"  # noqa: E501
)


config = dotenv_values(".env")
KEYPATH = config.get("UKRDC_STATS_KEYPATH")
SERVER = "ukrdc_live"
DEBUG = False


def _session(server: str) -> sessionmaker[Session]:
    """Cached sessionmaker for a server, failing early on missing config."""
    if not KEYPATH:
        raise RuntimeError(
            "Missing UKRDC_STATS_KEYPATH. Set it in your environment or in a .env file."
        )
    return get_sessionmaker(server, keypath=KEYPATH, caching=True)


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
            & (data["centre_code"] == "RCSLB")
            & (data["year"] == 2025)
            & (data["quarter"] == 2)
        ]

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
    print(data.head())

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


def extract_equivalent_ckd(
    centres: list[str], quarters: list[tuple[int, int]]
) -> pd.DataFrame:
    """Extract the CKD prevalent cohort for the given centres and quarters.

    Returns the cohort-wide frame; labelling and aggregation happen in
    ckd_label_and_aggregate. Mirrors
    scripts/example_extracts/extract_ckd_demog.py.
    """
    quarterly_reports = []
    with _session(SERVER)() as session:
        for year, quarter in quarters:
            _, quarter_end = _quarter_dates(year, quarter)
            print(f"calculating {year} Q{quarter}")

            ckd_prevalent_reports = []
            for centre in centres:
                print(f"calculating {centre}")
                # Extract prevalent
                try:
                    ckd_prevalent_report = ckd_prevalent(
                        session, centre, quarter_end, egfr_mode="last"
                    )
                except EmptyCohortError:
                    print(f"Empty cohort for {centre} {year} Q{quarter}")
                    continue
                except ValueError as e:
                    print(f"Skipping {centre} {year} Q{quarter}: {e}")
                    continue

                ckd_prevalent_reports.append(ckd_prevalent_report)

            ckd_prevalent_combined = (
                pd.concat(ckd_prevalent_reports, ignore_index=True)
                if ckd_prevalent_reports
                else pd.DataFrame()
            )

            # add year and quarter
            if not ckd_prevalent_combined.empty:
                ckd_prevalent_combined["year"] = year
                ckd_prevalent_combined["quarter"] = quarter
            quarterly_reports.append(ckd_prevalent_combined)

    return pd.concat(quarterly_reports, ignore_index=True)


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
            quarter_start, quarter_end = _quarter_dates(year, quarter)
            print(f"calculating {year} Q{quarter}")
            
            for centre in centres:
                report_incident = krt_incident(session, centre, quarter_end, quarter_start)
                report_incident["incidprev"] = "Incident"
                report_prevalent = krt_prevalent(session, centre, quarter_end)
                report_prevalent["incidprev"] = "Prevalent"
                combined = pd.concat([report_incident,report_prevalent])
                combined["year"] = year
                combined["quarter"] = quarter
                reports.append(combined)
           
    return pd.concat(reports, ignore_index=True)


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
    
    ckd_dataframe["clinictype_dup"] = ckd_dataframe["clinictype"]
    row_variables = []
    # cohort column -> previous extract's variable2 name, e.g. sex -> "Sex"
    attribute_names = {}

    with _session(SERVER)() as session:
        # aggregate all over clinic type: clinictype_dupe keeps it as a partition
        #if "clinic type" in remaining:
        #    ckd_dataframe = ckd_dataframe.assign(
        #        clinictype_dupe=ckd_dataframe["clinictype"]
        #    )
        #    column_variables.append("clinictype_dupe")
        #    row_variables.append("clinictype")
        #    attribute_names["clinictype"] = remaining.pop("clinic type")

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
        "quarter"
        #"rolling_year",
    ]
    row_variables = []
    attribute_names = {}
    krt_dataframe = krt_dataframe.assign(dialtplt_dup=krt_dataframe["dialtplt"])

    with _session(SERVER)() as session:
        # recode dialtplt to the previous extract's labels before the dup
        krt_dataframe = krt_dataframe.assign(
            dialtplt=krt_dataframe["dialtplt"].replace(DIALTPLT_MAP)
        )

        # partition by dialtplt and also melt it as the 'KRT type' rows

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

        krt_dataframe = adult_paed(session, krt_dataframe)
        

    if remaining:
        raise ValueError(f"Unsupported variables: {sorted(remaining.values())}")

    quarters = sorted(
        set(zip(krt_dataframe["year"], krt_dataframe["quarter"], strict=True))
    )
    rolling_years = _rolling_year_map(quarters)
    krt_dataframe["rolling_year"] = [
        rolling_years[(year, quarter)]
        for year, quarter in zip(
            krt_dataframe["year"], krt_dataframe["quarter"], strict=True
        )
    ]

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


def report_discrepancies(
    label: str, previous: pd.DataFrame, current: pd.DataFrame
) -> pd.DataFrame:
    """Compare previous and current extracts, print discrepancies, return comparison."""
    comparison = compare_counts(previous, current)
    discrepancies = comparison.loc[comparison["count_diff"] != 0]
    print(f"[{label}] rows previous={len(previous)}")
    print(f"[{label}] rows current={len(current)}")
    print(f"[{label}] matching={len(comparison) - len(discrepancies)}")
    print(f"[{label}] discrepancies={len(discrepancies)}")
    print(
        discrepancies.sort_values(
            "pct_diff",
            ascending=False,
            key=lambda series: series.abs().fillna(float("inf")),
        )
    )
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