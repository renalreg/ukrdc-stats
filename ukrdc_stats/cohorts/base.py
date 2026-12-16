"""Base cohort functions.

These functions define a set of core shared definitions which allow the
generation of cohorts from the ukrdc database.
"""

import datetime as dt

import numpy as np
import pandas as pd
import pandera.pandas as pa
from pandera.typing import DataFrame
from sqlalchemy.orm import Session

from ukrdc_stats.cohorts.query import (
    InvalidRowPolicy,
    query_ckd,
    query_krt_incident,
    query_krt_prevalent,
)
from ukrdc_stats.cohorts.schema import (
    ckd_prevalent_schema,
    krt_incident_schema,
    krt_prevalent_schema,
)
from ukrdc_stats.exceptions import MissingColumnError
from ukrdc_stats.labellers.biomarkers import egfr as label_egfr
from ukrdc_stats.labellers.demographics import age
from ukrdc_stats.labellers.geography import adult_paed, main_satellite_centres
from ukrdc_stats.utils.data import GENDER_GROUP_MAP
from ukrdc_stats.utils.data import egfr as calculate_egfr
from ukrdc_stats.validation.validate import validate_centre


def ckd_incident(
    session: Session,
    facility: str,
    end: dt.datetime,
    start: dt.datetime,
) -> None:
    """Placeholder for an incident CKD cohort; not yet implemented."""


def _filter_egfr(
    session: Session,
    ukrdc_base_data: pd.DataFrame,
    prevalence_point: dt.datetime,
    egfr_mode: str,
) -> pd.DataFrame:
    """Label each patient's eGFR and keep those at or below 15.

    Args:
        session (Session): UKRDC session
        ukrdc_base_data (pd.DataFrame): Base CKD cohort with result columns
        prevalence_point (dt.datetime): Prevalence point
        egfr_mode (str): "min" or "last", see ckd_prevalent.

    Returns:
        pd.DataFrame: Cohort filtered on egfr_min.
    """
    # Clean lab eGFR and max creatinine values returned as SQL subqueries
    for col in ("lab_egfr_min", "max_creatinine"):
        ukrdc_base_data[col] = pd.to_numeric(
            ukrdc_base_data[col].astype(str).str.replace(r"[<>]", "", regex=True),
            errors="coerce",
        )

    # Calculate eGFR from the max creatinine row for each patient
    has_crea = ukrdc_base_data["max_creatinine"].notna()
    if has_crea.any():
        ukrdc_base_data.loc[has_crea, "calc_egfr"] = ukrdc_base_data[has_crea].apply(
            lambda row: calculate_egfr(
                scr=row["max_creatinine"],
                scr_unit=row["max_creatinine_units"],
                scr_date=row["max_creatinine_date"],
                dob=row["birthtime"],
                sex=row["sex"],
            ),
            axis=1,
        )
    else:
        ukrdc_base_data["calc_egfr"] = None

    # Take the minimum of lab eGFR and calculated eGFR
    if egfr_mode == "last":
        # Most recent lab or calculated eGFR; replaces the SQL minimum above
        ukrdc_base_data = label_egfr(
            session, ukrdc_base_data, prevalence_point, mode="last"
        )
        ukrdc_base_data["egfr_min"] = ukrdc_base_data["egfr_last"]
    else:
        ukrdc_base_data["egfr_min"] = ukrdc_base_data[
            ["lab_egfr_min", "calc_egfr"]
        ].min(axis=1)

    # Error handling for low completeness egfr
    if ukrdc_base_data["egfr_min"].sum() / ukrdc_base_data.shape[0] < 0.1:
        raise ValueError("Low completeness egfr")

    # Apply cohort filtering logic
    cohort = ukrdc_base_data[
        (ukrdc_base_data.egfr_min <= 15) & ~ukrdc_base_data.egfr_min.isna()
    ].copy()

    # Truncate explicitly as the nullable Int64 schema won't coerce decimals
    cohort["egfr_min"] = np.trunc(cohort["egfr_min"].astype(float)).astype("Int64")
    return cohort


@pa.check_output(ckd_prevalent_schema)
def ckd_prevalent(
    session: Session,
    centre: str,
    prevalence_point: dt.datetime,
    egfr_mode: str = "last",
) -> DataFrame[ckd_prevalent_schema]:
    """Get the prevalent CKD cohort for a given facility and prevalence point.

    Note: Should this be more by centre?

    Args:
        session (Session): UKRDC session
        centre (str): Renal centre code
        prevalence_point (dt.datetime): Prevalence point
        egfr_mode (str, optional): "min" uses the lowest eGFR on record,
            "last" uses the most recent, "no_filter" skips eGFR entirely
            (no result items are queried and egfr_min is null).
            Defaults to "last".
    """
    filter_egfr = egfr_mode != "no_filter"

    # Get base data
    ukrdc_base_data = query_ckd(
        session, centre, prevalence_point, include_results=filter_egfr
    )

    # Label patients
    ukrdc_base_data = age(ukrdc_base_data, prevalence_point)

    if filter_egfr:
        cohort = _filter_egfr(session, ukrdc_base_data, prevalence_point, egfr_mode)
    else:
        cohort = ukrdc_base_data.copy()
        cohort["egfr_min"] = pd.Series(pd.NA, index=cohort.index, dtype="Int64")

    # label clinic types
    cohort.loc[:, "clinictype"] = cohort["admitreasoncode"].replace(
        {"902": "AKC", "903": "NEPH"},
    )
    cohort.loc[~cohort["clinictype"].isin(["AKC", "NEPH"]), "clinictype"] = "Other"

    cohort.loc[:, "sex"] = cohort["sex"].map(GENDER_GROUP_MAP).fillna("Missing")

    # fill na ethnicities
    cohort.loc[:, "ukkaethnicity"] = cohort["ukkaethnicity"].fillna("Missing")

    # TODO: this deduplication logic should be revisited and was motivated by
    # patient with low clearance and nephrology clinic on the same day.
    cohort = cohort.sort_values(
        by=["ukrdcid", "fromtime", "admitreasoncode"], ascending=[True, False, False]
    ).drop_duplicates(subset=["ukrdcid"], keep="first")

    # Apply centre labelling logic and filter anything not in the required centre
    cohort = main_satellite_centres(session, cohort)
    cohort = adult_paed(session, cohort)

    return cohort[cohort.centre_code == centre]


def _chain_treatments(
    base_cohort: pd.DataFrame, recovery_window: dt.timedelta
) -> pd.DataFrame:
    """Order each patient's treatments and flag where new timelines begin.

    Args:
        base_cohort (pd.DataFrame): Treatment records for the cohort.
        recovery_window (dt.timedelta): Gaps smaller than this are absorbed
            into the surrounding timeline.

    Returns:
        pd.DataFrame: Cohort with timeline_order, prev_* and new_timeline
            columns added.
    """
    base_cohort = base_cohort.sort_values(by=["ukrdcid", "fromtime", "totime"])
    base_cohort["timeline_order"] = base_cohort.groupby("ukrdcid").cumcount()

    # Get previous treatment's time bounds (within each patient)
    base_cohort["prev_fromtime"] = base_cohort.groupby("ukrdcid")["fromtime"].shift(1)
    base_cohort["prev_totime"] = base_cohort.groupby("ukrdcid")["totime"].shift(1)

    # Running max of all prior totimes: a record only starts a new timeline if
    # it is gapped from everything before it, not just its neighbour. This
    # catches records contained by an earlier, longer record (e.g. A contains
    # B and C with a gap between B and C).
    base_cohort["prev_max_totime"] = base_cohort.groupby("ukrdcid")["totime"].transform(
        lambda s: s.cummax().shift(1)
    )
    base_cohort["new_timeline"] = base_cohort["prev_max_totime"].isna() | (
        base_cohort["prev_max_totime"] + recovery_window < base_cohort["fromtime"]
    )

    # Equality check for duplicate records (same start and end as neighbour)
    base_cohort["is_equal"] = (
        base_cohort["prev_fromtime"] == base_cohort["fromtime"]
    ) & (base_cohort["prev_totime"] == base_cohort["totime"])

    return base_cohort


def _clean_totime(base_cohort: pd.DataFrame) -> pd.DataFrame:
    """Fill open-ended and post-death totimes with a far-future sentinel.

    The current record will typically be open (totime is NaT); treating
    these as infinities makes computing equalities easier. The function
    also cleans totimes where a date of death is present, and could be
    expanded to handle records that were never closed.

    Args:
        base_cohort (pd.DataFrame): Base cohort dataframe

    Returns:
        pd.DataFrame: Cleaned base cohort dataframe
    """
    # conveniently large number to represent infinity
    infinity = dt.datetime(2200, 1, 1)

    if "totime" not in base_cohort.columns:
        raise MissingColumnError("totime column not found in base_cohort")

    # Replace NaT with infinity
    base_cohort.loc[base_cohort["totime"].isna(), "totime"] = infinity

    if "deathtime" in base_cohort.columns:
        base_cohort.loc[base_cohort["deathtime"].isna(), "deathtime"] = infinity
        mask = base_cohort["totime"] >= base_cohort["deathtime"]
        base_cohort.loc[mask, "totime"] = base_cohort.loc[mask, "deathtime"]

    return base_cohort


def _clean_equal_records(base_cohort: pd.DataFrame) -> pd.DataFrame:
    """Remove records that are equal to the previous record.

    Args:
        base_cohort (pd.DataFrame): Base cohort dataframe

    Returns:
        pd.DataFrame: Cleaned base cohort dataframe
    """
    if "is_equal" not in base_cohort.columns:
        raise MissingColumnError("is_equal column not found in base_cohort")

    # Rule 1: where equal records of same modality are present in different
    # centres merge records. This for cases where multiple centres fill in
    # treatment timeline
    equal_records = base_cohort[base_cohort["is_equal"]]
    for record in equal_records.itertuples():
        # earlier iterations may already have dropped this record or its predecessor
        if record.Index not in base_cohort.index:
            continue
        prev_rows = base_cohort.loc[
            (record.ukrdcid == base_cohort.ukrdcid)
            & (record.timeline_order - 1 == base_cohort.timeline_order)
        ]
        if prev_rows.empty:
            continue
        # itertuples gives a single row object so comparisons yield scalars
        prev_record = next(prev_rows.itertuples())

        # if the centre of equal records isn't equal we attemp to keep the one
        # that matches the ckd centre. Note that we may want to expand this to
        # starts and contains as well
        if prev_record.sendingfacility != record.sendingfacility:
            ckd_centres = {
                c for c in (prev_record.ckd_centre, record.ckd_centre) if pd.notna(c)
            }
            prev_matches = prev_record.sendingfacility in ckd_centres
            curr_matches = record.sendingfacility in ckd_centres
            if prev_matches and not curr_matches:
                # Keep the previous record and remove the current one
                base_cohort = base_cohort.drop(record.Index)
            elif curr_matches and not prev_matches:
                # drop previous record, keep current
                base_cohort = base_cohort.drop(prev_record.Index)

    return base_cohort


def _label_timeline(krt_incident_cohort: pd.DataFrame) -> pd.DataFrame:
    """Label each record with its treatment timeline bounds and length.

    Args:
        krt_incident_cohort (pd.DataFrame): KRT incident cohort dataframe

    Returns:
        pd.DataFrame: KRT incident cohort dataframe with treatment labels
    """
    if "new_timeline" not in krt_incident_cohort.columns:
        raise MissingColumnError("new_timeline column not found in krt_incident_cohort")

    timeline_start = (
        krt_incident_cohort[krt_incident_cohort["new_timeline"]][
            ["ukrdcid", "fromtime"]
        ]
        .sort_values("fromtime", ascending=False)
        .drop_duplicates("ukrdcid", keep="first")
    )
    timeline_start = timeline_start.rename(columns={"fromtime": "timeline_start"})

    timeline_stop = (
        krt_incident_cohort.groupby("ukrdcid", as_index=False)["totime"]
        .max()
        .rename(columns={"totime": "timeline_stop"})
    )

    timeline = timeline_start.merge(timeline_stop, on="ukrdcid", how="inner")
    timeline["timeline_length"] = timeline["timeline_stop"] - timeline["timeline_start"]

    krt_incident_cohort = krt_incident_cohort.merge(timeline, on="ukrdcid", how="left")
    krt_incident_cohort["length_of_life"] = (
        krt_incident_cohort["deathtime"] - krt_incident_cohort["timeline_start"]
    )

    return krt_incident_cohort


def _reassign_transplants(singular_cohort: pd.DataFrame) -> pd.DataFrame:
    """Reassign transplants to the supervision, not transplanting, centre.

    Todo:
        1) How to handle unsuccessful transplants?
        2) How to handle patients with no ckd centre?
        3) do we need to improve the logic with conditions like time since
        transplant proceedure (i.e we only reassign if patient had transplant
        with 90 days to exclude patients whose treatment is being tranfered between centres)

    Args:
        singular_cohort (pd.DataFrame): Singular cohort dataframe

    Returns:
        pd.DataFrame: Singular cohort dataframe with transplants reassigned
    """
    # In instance of admissionsource we reassign
    # how do we handle things like 999?
    transfer_in_mask = (
        (singular_cohort.dialtplt == "TX")
        & (singular_cohort.admitreasoncode != "120")
        & (singular_cohort.admissionsourcecode != singular_cohort.centre_code)
        & (singular_cohort.admissionsourcecode != "999")
        & (singular_cohort.admissionsourcecode != "ABROAD")
        & ((singular_cohort.totime - singular_cohort.fromtime) < dt.timedelta(days=30))
        & ~singular_cohort.admissionsourcecode.isna()
    )

    # DEBUG
    # debug_mask_old = singular_cohort[transfer_in_mask]
    # debug_mask_new = singular_cohort[transfer_in_mask & (singular_cohort.admitreasoncode != "120")]

    singular_cohort.loc[transfer_in_mask, "centre_code"] = singular_cohort.loc[
        transfer_in_mask, "admissionsourcecode"
    ]

    return singular_cohort


def _label_incident(
    krt_new_cohort: pd.DataFrame,
    recovery_window: dt.timedelta = dt.timedelta(days=90),
) -> pd.DataFrame:
    """Apply the UKRR acute/chronic dialysis discrimination to UKRDC patients.

    Args:
        krt_new_cohort (pd.DataFrame): Incident cohort with timeline labels.
        recovery_window (dt.timedelta): Window used to decide chronic status.

    Returns:
        pd.DataFrame: DataFrame with acute/chronic labels
    """
    # anyone who receives a transplant at any point is coded as chronic as long
    #  as it doesn't fail within 14 days. At this point there shouldn't be any
    # patients with historic transplants
    group1_ids = krt_new_cohort[
        (krt_new_cohort.dialtplt == "TX")
        & ((krt_new_cohort.totime - krt_new_cohort.fromtime) > dt.timedelta(days=14))
    ].ukrdcid.unique()

    # code as chronic if on dialysis for greater than 90 days starting on dialysis
    # removed condition for modality to be dialysis to include failed transplants
    group2_ids = krt_new_cohort[
        (krt_new_cohort.timeline_length > recovery_window)
        # & (krt_new_cohort.fromtime == krt_new_cohort.timeline_start)
        # & krt_new_cohort.dialtplt.isin(["PD", "HD"])
    ].ukrdcid.unique()

    # patients with ckd centre who die within 90 days, and modality which is not accute
    # we may need to verify with egfr.
    group3_ids = krt_new_cohort[
        (krt_new_cohort.timeline_length < recovery_window)
        & (krt_new_cohort.length_of_life < recovery_window)
        & (krt_new_cohort.acute == "0")
        & krt_new_cohort.ckd_centre.notna()
    ].ukrdcid.unique()

    # Patients whose last treatment is a transfer out of a type that implies
    # they remain on treatment
    # TODO: include 85, 86? condition on length of life?
    # Exclude patients within this group with transfer in code?
    group4_ids = krt_new_cohort[
        (krt_new_cohort.timeline_stop == krt_new_cohort.totime)
        & (krt_new_cohort.timeline_length < recovery_window)
        & (krt_new_cohort.dischargereasoncode.isin(["38", "30", "91", "92"]))
        & (krt_new_cohort.acute == "0")
    ].ukrdcid.unique()

    # filter down to chronic krt patients
    chronic_ids = set(group1_ids) | set(group2_ids) | set(group3_ids) | set(group4_ids)

    krt_new_cohort["incident"] = False
    krt_new_cohort.loc[krt_new_cohort["ukrdcid"].isin(chronic_ids), "incident"] = True

    return krt_new_cohort


@pa.check_output(krt_incident_schema)
def krt_incident(
    session: Session,
    centre: str,
    end_date: dt.datetime,
    start_date: dt.datetime | None = None,
    recovery_window: dt.timedelta = dt.timedelta(days=90),
    sending_extract: str = "UKRDC",
    ukrdcids: list[str] | None = None,
    on_invalid: InvalidRowPolicy = "drop",
) -> DataFrame[krt_incident_schema]:
    """Get the incident KRT cohort for a centre, its satellites and date range.

    Args:
        session (Session): UKRDC session
        centre (str): Renal centre code
        end_date (dt.datetime): End date
        start_date (Optional[dt.datetime], optional): Start date. If not
            set it defaults to a year prior to the end date.
        recovery_window (dt.timedelta, optional): Time window for recovery
            used to determine chronic status. Defaults to 90 days.
        sending_extract (str, optional): Sending extract to filter patient
            records by, e.g. "UKRR". Defaults to "UKRDC".
        ukrdcids (Optional[list[str]], optional): Restrict the cohort to
            these ukrdcids (within the centre's eligible patients).
            Defaults to None.
        on_invalid (InvalidRowPolicy, optional): How to handle treatments
            which end before they start: "drop" removes them with a warning,
            "keep" retains them with a warning, "raise" raises
            DataQualityError. Defaults to "drop".
    """
    validate_centre(session, centre)

    if not start_date:
        start_date = end_date - dt.timedelta(days=365)

    if start_date > end_date:
        raise ValueError("Start date must be before end date")

    # extract, clean and label the patient records used to calculate incidence
    base_cohort = query_krt_incident(
        session,
        centre,
        end_date,
        start_date,
        recovery_window,
        sending_extract,
        ukrdcids,
        on_invalid=on_invalid,
    )
    base_cohort["dialtplt"] = base_cohort["registry_code_type"].copy()
    base_cohort.loc[
        (base_cohort["dialtplt"] == "HD") & (base_cohort["qbl05"] == "HOME"), "dialtplt"
    ] = "HHD"

    base_cohort = _clean_totime(base_cohort)
    base_cohort = _chain_treatments(base_cohort, recovery_window)
    base_cohort = _label_timeline(base_cohort)
    base_cohort = _clean_equal_records(base_cohort)

    # Remove patients with timelines beginning before analysis window or historic tx
    base_cohort = base_cohort[
        (base_cohort.timeline_start >= start_date)
        & (base_cohort.timeline_start <= end_date)
        & ~base_cohort.historic_tx
    ].copy()

    base_cohort = _label_incident(base_cohort, recovery_window)

    # reduce down to one row per patient
    singular_cohort = (
        base_cohort[base_cohort.timeline_start == base_cohort.fromtime]
        .sort_values("totime", ascending=False)
        .drop_duplicates("ukrdcid", keep="first")
    )

    # TODO: update main_satellite_centres logic
    singular_cohort = main_satellite_centres(
        session, singular_cohort, outlier_mapping_mode="otherise"
    )
    singular_cohort = _reassign_transplants(singular_cohort)

    return singular_cohort[
        singular_cohort.incident & (singular_cohort.centre_code == centre)
    ]


@pa.check_output(krt_prevalent_schema)
def krt_prevalent(
    session: Session,
    facility: str,
    prevalence_point: dt.datetime,
    sending_extract: str = "UKRDC",
    on_invalid: InvalidRowPolicy = "drop",
) -> DataFrame[krt_prevalent_schema]:
    """Get the prevalent KRT cohort for a given facility and prevalence point.

    Args:
        session (Session): UKRDC session
        facility (str): Facility code
        prevalence_point (dt.datetime): Prevalence point
        sending_extract (str, optional): Sending extract to filter patient
            records by, e.g. "UKRR". Defaults to "UKRDC".
        on_invalid (InvalidRowPolicy, optional): How to handle treatments
            which end before they start. Defaults to "drop".

    Returns:
        krt_prevalent_schema: Prevalent KRT cohort
    """
    base_cohort = query_krt_prevalent(
        session,
        facility,
        prevalence_point,
        sending_extract=sending_extract,
        on_invalid=on_invalid,
    )
    base_cohort["dialtplt"] = base_cohort["registry_code_type"]
    base_cohort.loc[
        (base_cohort["dialtplt"] == "HD") & (base_cohort["qbl05"] == "HOME"), "dialtplt"
    ] = "HHD"

    # TODO: more logic around recovery window and treatment relationship
    # to the prevalence point
    #
    # Sort by fromtime first makes code more robust against treatment records
    # that haven't been closed.
    singular_cohort = (
        base_cohort[
            (base_cohort.fromtime <= prevalence_point)
            & ((base_cohort.totime > prevalence_point) | base_cohort.totime.isna())
        ]
        .sort_values(["fromtime", "totime"], ascending=False)
        .drop_duplicates("ukrdcid", keep="first")
    )

    singular_cohort = main_satellite_centres(
        session, singular_cohort, outlier_mapping_mode="otherise"
    )
    return _reassign_transplants(singular_cohort)
