"""
Condominium (class 299) support for comps.py: residential condo units and
deeded parking spaces.

Condo PINs don't fit the square-footage comparison comps.py uses for houses:
the Assessor records no building square footage for a condo unit. Instead it
values the whole condominium as one building and gives each PIN (every unit
and every deeded parking space) a share of that value equal to its
percentage of ownership ("proration rate"). So the evidence that matters for
a condo appeal is different:

1. Sales in the subject's own building. Each arm's-length sale, divided by
   the ownership share of the PIN(s) it conveyed (a unit and its parking
   space usually sell together on one deed), implies a value for the whole
   building. If the building's sales imply a lower total value than the
   Assessor's, every PIN in it is overvalued by the same proportion -- the
   standard condo overvaluation argument.
2. Uniformity inside the building: whether the subject is valued at the same
   assessed value per 1% of ownership as every other PIN in it.
3. Uniformity across nearby buildings: the Assessor's current values as a
   share of recent sale prices (the assessment-to-sales ratio) for condo sales
   nearby, compared with the same ratio in the subject's building. Prices
   move year to year while the assessment stays put, so each building sale is
   compared only with nearby sales from the same calendar year, in buildings
   of a similar age.

comps.py hands class-299 PINs to run_condo(); everything else stays there.
"""
import sys
from pathlib import Path

import pandas as pd
import requests

import research

from filing_prompt import CONDO_FILING, FilingPlan, remove_stale_prompt, write_filing_prompt
from comps import (
    AGE_TOLERANCE_YEARS,
    FORM_TEXT_FIELD_MAX_CHARS,
    MAPSERVER,
    MAX_COMPARABLE_PINS,
    RESIDENTIAL_ASSESSMENT_LEVEL,
    SALES_DATASET,
    SEARCH_RADIUS_MILES,
    assessment_year,
    build_narrative_pdf,
    fetch_appeal_history,
    fetch_ground_photo,
    normalize_pin,
    soql_pin_list,
)

CONDO_CLASSES = {"299"}

# Assessor - Condominium Unit Characteristics: proration rate (percentage of
# ownership), parking/common-area flags and year built for every condo PIN.
CONDO_CHARS_DATASET = "https://datacatalog.cookcountyil.gov/resource/3r7i-mrz4.json"

# Sales from this many years before the assessment year onward count as
# evidence. Older sales say less about the current market.
CONDO_SALE_LOOKBACK_YEARS = 3

# A building whose assessment-to-sales ratio is less than this much above the
# neighborhood's is within normal noise, not a uniformity problem.
UNIFORMITY_MARGIN = 0.05

# Fewer nearby sales than this in a sale year makes that year's neighborhood
# ratio too thin to cite.
MIN_NEIGHBORHOOD_SALES = 5

# An in-building PIN valued more than this much above the building's median
# assessed value per 1% of ownership is out of line with its neighbors.
IN_BUILDING_TOLERANCE = 0.01

# The Board of Review's appeal checklist (D3 Appeal Checklist, 9-18-2023,
# "Condominium appeals at the Board of Review") bases condo appeals on sales
# in the subject's own building in the past 3 years, or an appraisal when
# sales are few, and allows a uniformity analysis only for buildings of this
# many units or fewer.
BOR_CONDO_UNIFORMITY_MAX_UNITS = 4
BOR_CHECKLIST_URL = ("https://www.cookcountyboardofreview.com/sites/g/files/ywwepo261/files/"
                     "document/file/2023-09/D3_Appeal_Checklist_9-18-2023.pdf")

CONDO_OVERVALUATION_EXPLANATION = "Building sales imply lower value"
CONDO_UNIFORMITY_EXPLANATION = "Nearby condos assessed lower vs sales"
CONDO_IN_BUILDING_EXPLANATION = "Unit valued above others per % share"
for _text in (CONDO_OVERVALUATION_EXPLANATION, CONDO_UNIFORMITY_EXPLANATION,
              CONDO_IN_BUILDING_EXPLANATION):
    assert len(_text) <= FORM_TEXT_FIELD_MAX_CHARS, _text

MILES_PER_DEGREE_LAT = 69.0


def is_condo(attrs: dict) -> bool:
    return str(attrs.get("BCLASS")) in CONDO_CLASSES


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def fetch_condo_characteristics(pin14: str) -> dict:
    """The subject's own row from the condo characteristics dataset, latest
    year first."""
    resp = requests.get(CONDO_CHARS_DATASET, params={
        "pin": pin14, "$order": "year DESC", "$limit": 1,
    }, timeout=30)
    resp.raise_for_status()
    rows = resp.json()
    if not rows:
        raise ValueError(
            f"PIN {pin14} is class 299 but has no row in the Assessor's condominium "
            "characteristics dataset, so its ownership share is unknown."
        )
    return rows[0]


def fetch_building_pins(chars: dict) -> pd.DataFrame:
    """Every PIN valued together with the subject: the same tieback key PIN
    (the Assessor's own grouping of one condominium declaration), falling back
    to the same PIN10 if the dataset has no tieback key."""
    key_field, key = ("tieback_key_pin", chars.get("tieback_key_pin"))
    if not key:
        key_field, key = ("pin10", chars["pin10"])
    resp = requests.get(CONDO_CHARS_DATASET, params={
        key_field: key, "year": chars["year"], "$limit": 5000,
    }, timeout=30)
    resp.raise_for_status()
    df = pd.DataFrame(resp.json())
    df["proration_rate"] = pd.to_numeric(df["card_proration_rate"], errors="coerce")
    for col in ("is_parking_space", "is_common_area"):
        df[col] = df.get(col, False)
        df[col] = df[col].fillna(False).astype(bool)
    # A PIN can have several cards; the PIN's share is the sum of its cards.
    agg = df.groupby("pin", as_index=False).agg(
        pin10=("pin10", "first"),
        proration_rate=("proration_rate", "sum"),
        is_parking_space=("is_parking_space", "any"),
        is_common_area=("is_common_area", "any"),
    )
    values = fetch_parcel_values(agg["pin"].tolist())
    agg = agg.merge(values, left_on="pin", right_on="PIN14", how="left").drop(columns="PIN14")
    agg["assessed_per_1pct"] = agg["CURRENTVALUE_TOTAL"] / (agg["proration_rate"] * 100)
    return agg.sort_values("pin").reset_index(drop=True)


def fetch_parcel_values(pins: list[str]) -> pd.DataFrame:
    """Current Assessor value, unit number, address and location per PIN14,
    from the same CookViewer parcel layer comps.py uses."""
    cols = ["PIN14", "PIN14_dash", "PIN10", "UNITNO", "street_address",
            "CURRENTVALUE_TOTAL", "latitude", "longitude"]
    frames = []
    for i in range(0, len(pins), 200):
        chunk = pins[i:i + 200]
        resp = requests.post(MAPSERVER, data={
            "f": "json",
            "where": "PIN14 IN (" + ",".join(f"'{p}'" for p in chunk) + ")",
            "outFields": ",".join(cols),
            "returnGeometry": "false",
        }, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"Assessor API error: {data['error']}")
        frames.append(pd.DataFrame([f["attributes"] for f in data.get("features", [])]))
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=cols)
    for col in cols:
        if col not in df:
            df[col] = None
    return df[cols].drop_duplicates("PIN14")


def _fetch_sales(where: str) -> pd.DataFrame:
    resp = requests.get(SALES_DATASET, params={
        "$select": "pin,sale_date,sale_price,doc_no,num_parcels_sale,nbhd,class",
        "$where": (
            f"{where} "
            "AND sale_filter_less_than_10k = false "
            "AND sale_filter_deed_type = false "
            "AND sale_filter_same_sale_within_365 = false"
        ),
        "$order": "sale_date DESC",
        "$limit": 50000,
    }, timeout=60)
    resp.raise_for_status()
    df = pd.DataFrame(resp.json())
    if df.empty:
        return pd.DataFrame(columns=["pin", "sale_date", "sale_price", "doc_no", "num_parcels_sale"])
    df["sale_date"] = pd.to_datetime(df["sale_date"])
    df["sale_price"] = pd.to_numeric(df["sale_price"], errors="coerce")
    if "num_parcels_sale" in df:
        df["num_parcels_sale"] = pd.to_numeric(df["num_parcels_sale"], errors="coerce").fillna(1)
    else:
        df["num_parcels_sale"] = 1
    return df


def group_sales_by_deed(sales: pd.DataFrame) -> pd.DataFrame:
    """One row per sale document. A unit sold with its parking space shows up
    as two PIN rows sharing a doc_no and the full price; collapse them.
    Sales whose deed conveyed PINs we can't see (num_parcels_sale larger than
    the PINs listed) are dropped -- their price covers property we can't
    account for."""
    if sales.empty:
        return pd.DataFrame(columns=["doc_no", "sale_date", "sale_price", "pins", "n_pins"])
    sales = sales.copy()
    sales["doc_no"] = sales["doc_no"].fillna(sales["pin"] + "@" + sales["sale_date"].astype(str))
    grouped = sales.groupby("doc_no", as_index=False).agg(
        sale_date=("sale_date", "first"),
        sale_price=("sale_price", "first"),
        pins=("pin", lambda s: sorted(set(s))),
        num_parcels_sale=("num_parcels_sale", "max"),
    )
    grouped["n_pins"] = grouped["pins"].str.len()
    grouped = grouped[grouped["n_pins"] >= grouped["num_parcels_sale"]]
    return grouped.drop(columns="num_parcels_sale").reset_index(drop=True)


def fetch_building_sales(building: pd.DataFrame, year: int) -> pd.DataFrame:
    """Arm's-length sales of PINs in the subject's building, with the building
    value each one implies."""
    pins = building["pin"].tolist()
    cutoff = year - CONDO_SALE_LOOKBACK_YEARS
    sales = _fetch_sales(f"pin in {soql_pin_list(pins)} AND year >= {cutoff}")
    deeds = group_sales_by_deed(sales)
    if deeds.empty:
        return deeds
    by_pin = building.set_index("pin")
    in_building = deeds["pins"].apply(lambda ps: all(p in by_pin.index for p in ps))
    deeds = deeds[in_building].copy()
    deeds["units"] = deeds["pins"].apply(
        lambda ps: ", ".join(str(by_pin.at[p, "UNITNO"] or p) for p in ps))
    deeds["ownership_share"] = deeds["pins"].apply(
        lambda ps: sum(by_pin.at[p, "proration_rate"] for p in ps))
    deeds["assessor_market_value"] = deeds["pins"].apply(
        lambda ps: sum(by_pin.at[p, "CURRENTVALUE_TOTAL"] for p in ps)) / RESIDENTIAL_ASSESSMENT_LEVEL
    deeds["implied_building_value"] = deeds["sale_price"] / deeds["ownership_share"]
    deeds["assessment_to_sale_ratio"] = deeds["assessor_market_value"] / deeds["sale_price"]
    return deeds.sort_values("sale_date", ascending=False).reset_index(drop=True)


def fetch_year_built(pin10s: list[str], year: int) -> pd.DataFrame:
    frames = []
    for i in range(0, len(pin10s), 200):
        chunk = pin10s[i:i + 200]
        resp = requests.get(CONDO_CHARS_DATASET, params={
            "$select": "pin10, max(char_yrblt) as year_built",
            "$where": f"year = '{year}' AND pin10 in {soql_pin_list(chunk)}",
            "$group": "pin10",
            "$limit": 5000,
        }, timeout=60)
        resp.raise_for_status()
        frames.append(pd.DataFrame(resp.json()))
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if df.empty:
        return pd.DataFrame(columns=["pin10", "year_built"])
    df["year_built"] = pd.to_numeric(df["year_built"], errors="coerce")
    return df


def fetch_neighborhood_sales(subject: dict, building_pins: set[str], year: int,
                             subject_year_built: float | None) -> pd.DataFrame:
    """Arm's-length condo sales in the subject's Assessor neighborhood, within
    SEARCH_RADIUS_MILES, outside the subject's own building, in buildings built
    within AGE_TOLERANCE_YEARS of the subject's, each with the Assessor's
    current value of what sold as a share of the price."""
    cutoff = year - CONDO_SALE_LOOKBACK_YEARS
    nbhd = subject["neighborhood_code"]
    classes = ",".join(f"'{c}'" for c in sorted(CONDO_CLASSES))
    sales = _fetch_sales(f"nbhd = '{nbhd}' AND class in ({classes}) AND year >= {cutoff}")
    sales = sales[~sales["pin"].isin(building_pins)]
    deeds = group_sales_by_deed(sales)
    if deeds.empty:
        return deeds
    values = fetch_parcel_values(sorted({p for ps in deeds["pins"] for p in ps})).set_index("PIN14")
    have_all = deeds["pins"].apply(lambda ps: all(p in values.index for p in ps))
    deeds = deeds[have_all].copy()
    deeds["address"] = deeds["pins"].apply(lambda ps: values.at[ps[0], "street_address"])
    deeds["assessor_market_value"] = deeds["pins"].apply(
        lambda ps: sum(values.at[p, "CURRENTVALUE_TOTAL"] or 0 for p in ps)) / RESIDENTIAL_ASSESSMENT_LEVEL
    deeds["latitude"] = deeds["pins"].apply(lambda ps: values.at[ps[0], "latitude"])
    deeds["longitude"] = deeds["pins"].apply(lambda ps: values.at[ps[0], "longitude"])
    deeds["distance_miles"] = _distance_miles(
        subject["latitude"], subject["longitude"], deeds["latitude"], deeds["longitude"])
    deeds = deeds[(deeds["distance_miles"] <= SEARCH_RADIUS_MILES) & (deeds["assessor_market_value"] > 0)]
    deeds["assessment_to_sale_ratio"] = deeds["assessor_market_value"] / deeds["sale_price"]
    deeds["pin10"] = deeds["pins"].str[0].str[:10]
    deeds = deeds.merge(fetch_year_built(sorted(deeds["pin10"].unique()), year), on="pin10", how="left")
    if subject_year_built:
        deeds = deeds[(deeds["year_built"] - subject_year_built).abs() <= AGE_TOLERANCE_YEARS]
    return deeds.sort_values("distance_miles").reset_index(drop=True)


def _distance_miles(lat0, lon0, lat, lon):
    import numpy as np
    dlat = (lat - lat0) * MILES_PER_DEGREE_LAT
    dlon = (lon - lon0) * MILES_PER_DEGREE_LAT * np.cos(np.radians(lat0))
    return np.sqrt(dlat ** 2 + dlon ** 2)


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def analyze(subject: dict, building: pd.DataFrame, building_sales: pd.DataFrame,
            nbhd_sales: pd.DataFrame | None, percentile: float) -> dict:
    """Work out which arguments the data supports and what to ask for."""
    me = building[building["pin"] == subject["PIN14"]].iloc[0]
    current_mv = subject["CURRENTVALUE_TOTAL"] / RESIDENTIAL_ASSESSMENT_LEVEL
    assessor_building_value = building["CURRENTVALUE_TOTAL"].sum() / RESIDENTIAL_ASSESSMENT_LEVEL
    result = {
        "share": me["proration_rate"],
        "current_mv": current_mv,
        "assessor_building_value": assessor_building_value,
        "cases": [],
    }

    # In-building uniformity.
    others = building[(building["pin"] != subject["PIN14"]) & building["assessed_per_1pct"].notna()]
    building_median_per_1pct = others["assessed_per_1pct"].median() if not others.empty else None
    result["building_median_per_1pct"] = building_median_per_1pct
    result["my_per_1pct"] = me["assessed_per_1pct"]
    if building_median_per_1pct and me["assessed_per_1pct"] > building_median_per_1pct * (1 + IN_BUILDING_TOLERANCE):
        result["cases"].append({
            "kind": "in_building",
            "desired_mv": building_median_per_1pct * me["proration_rate"] * 100 / RESIDENTIAL_ASSESSMENT_LEVEL,
        })

    # Overvaluation from the building's own sales.
    result["n_building_sales"] = len(building_sales)
    if not building_sales.empty:
        implied = building_sales["implied_building_value"]
        median_implied = implied.median()
        result["median_implied_building_value"] = median_implied
        result["building_ratio"] = building_sales["assessment_to_sale_ratio"].median()
        if median_implied < assessor_building_value:
            target = implied.quantile(percentile / 100)
            result["cases"].append({
                "kind": "overvaluation",
                "desired_mv": target * me["proration_rate"],
                "target_building_value": target,
            })

    # Uniformity against nearby buildings, matched by sale year.
    if nbhd_sales is not None:
        result["n_nbhd_sales"] = len(nbhd_sales)
    if nbhd_sales is not None and not nbhd_sales.empty:
        by_year = nbhd_sales.groupby(nbhd_sales["sale_date"].dt.year)["assessment_to_sale_ratio"] \
            .agg(["count", "median"])
        by_year = by_year[by_year["count"] >= MIN_NEIGHBORHOOD_SALES]
        result["nbhd_by_year"] = by_year
        if not building_sales.empty and not by_year.empty:
            years = building_sales["sale_date"].dt.year
            matched = building_sales[years.isin(by_year.index)].copy()
            if not matched.empty:
                matched["nbhd_ratio"] = matched["sale_date"].dt.year.map(by_year["median"])
                matched["relative"] = matched["assessment_to_sale_ratio"] / matched["nbhd_ratio"]
                relative = matched["relative"].median()
                result["matched_sales"] = matched
                result["relative_ratio"] = relative
                if relative > 1 + UNIFORMITY_MARGIN:
                    result["cases"].append({
                        "kind": "neighborhood_uniformity",
                        "desired_mv": current_mv / relative,
                    })

    if result["cases"]:
        best = min(result["cases"], key=lambda c: c["desired_mv"])
        result["desired_mv"] = best["desired_mv"]
        result["recommended"] = bool(best["desired_mv"] < current_mv)
    else:
        result["recommended"] = False
    n_units = int((~building["is_parking_space"] & ~building["is_common_area"]).sum())
    result["n_units"] = n_units
    kinds = {c["kind"] for c in result["cases"]}
    # Comparing against other buildings is the only argument, and the Board of
    # Review doesn't accept that for a building this size.
    result["weak_at_bor"] = bool(
        result["recommended"] and kinds == {"neighborhood_uniformity"}
        and n_units > BOR_CONDO_UNIFORMITY_MAX_UNITS
    )
    result["related"] = []
    result["sales_above_assessment"] = bool(
        not building_sales.empty and result.get("building_ratio", 1) < 1
    )
    return result


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def describe_subject(subject: dict, chars: dict, building: pd.DataFrame, a: dict) -> str:
    n_units = int((~building["is_parking_space"] & ~building["is_common_area"]).sum())
    n_parking = int(building["is_parking_space"].sum())
    kind = "deeded parking space" if str(chars.get("is_parking_space")).lower() == "true" \
        else "residential condominium unit"
    unit = f", unit {subject['UNITNO']}" if subject.get("UNITNO") else ""
    built = chars.get("char_yrblt")
    built_str = f", built {int(float(built))}" if built else ""
    return (
        f"My property ({subject['PIN14_dash']}, {subject['street_address']}{unit}) is a class "
        f"{subject['BCLASS']} {kind} with a {_pct(a['share'])} ownership share of a condominium "
        f"of {n_units} units and {n_parking} parking spaces ({len(building)} PINs{built_str}). "
        f"The Assessor's {subject['current_value_desc'] or 'current'} value for it is "
        f"${a['current_mv']:,.0f} (assessed ${subject['CURRENTVALUE_TOTAL']:,.0f}), which "
        f"values the whole condominium at ${a['assessor_building_value']:,.0f}."
    )


def format_building_sale(row: pd.Series) -> str:
    return (
        f"* {row['sale_date']:%b %Y}: {row['units']} sold for ${row['sale_price']:,.0f} "
        f"({_pct(row['ownership_share'])} of the condominium), implying a building value of "
        f"${row['implied_building_value']:,.0f}. The Assessor values what sold at "
        f"${row['assessor_market_value']:,.0f}, {row['assessment_to_sale_ratio']:.0%} of the price."
    )


def build_condo_narrative(subject: dict, chars: dict, building: pd.DataFrame,
                          building_sales: pd.DataFrame, nbhd_sales: pd.DataFrame | None,
                          a: dict) -> str:
    lines = [describe_subject(subject, chars, building, a), ""]
    if subject.get("last_appeal_year") is not None and pd.notna(subject.get("last_appeal_year")):
        lines += [
            f"(For reference: my last Board of Review appeal was in "
            f"{int(subject['last_appeal_year'])}, result: {subject['last_appeal_result']}.)", "",
        ]

    if building_sales.empty:
        lines += [
            f"There were no arm's-length sales in my building in the last "
            f"{CONDO_SALE_LOOKBACK_YEARS} years to test the Assessor's building value against.", "",
        ]
    else:
        lines += [f"Arm's-length sales in my building since "
                  f"{int(chars['year']) - CONDO_SALE_LOOKBACK_YEARS}:", ""]
        lines += [format_building_sale(r) for _, r in building_sales.iterrows()]
        lines += [
            "",
            f"Median building value implied by these sales: "
            f"${a['median_implied_building_value']:,.0f}, against the Assessor's "
            f"${a['assessor_building_value']:,.0f}.",
            "",
        ]

    for case in a["cases"]:
        if case["kind"] == "overvaluation":
            lines += [
                f"The sales in my building imply the condominium is worth less than the Assessor's "
                f"value. Applying my {_pct(a['share'])} share to a building value of "
                f"${case['target_building_value']:,.0f} gives a market value of "
                f"${case['desired_mv']:,.0f}.", "",
            ]
        elif case["kind"] == "in_building":
            lines += [
                f"My PIN is assessed at ${a['my_per_1pct']:,.0f} per 1% of ownership, while the "
                f"other PINs in my building have a median of ${a['building_median_per_1pct']:,.0f} "
                f"per 1%. Valued like my neighbors, my market value would be "
                f"${case['desired_mv']:,.0f}.", "",
            ]
        elif case["kind"] == "neighborhood_uniformity":
            lines += neighborhood_lines(subject, chars, a) + [
                f"Relative to sale prices, my building is assessed about "
                f"{a['relative_ratio'] - 1:.0%} higher than comparable condominiums nearby. "
                f"Assessed at the same level as they are, my market value would be "
                f"${case['desired_mv']:,.0f}.", "",
            ]

    if "matched_sales" in a and not any(c["kind"] == "neighborhood_uniformity" for c in a["cases"]):
        lines += ["(Context, not an argument for a reduction:)"] + neighborhood_lines(subject, chars, a)

    if a["related"] and a["recommended"]:
        lines.append("This appeal also covers the other PIN(s) of the same property. The same "
                     "building evidence applies to each, in proportion to its ownership share:")
        lines.append("")
        lines += [f"* {r['pin_dash']} ({r['label']}, {_pct(r['share'])} share): Assessor's "
                  f"${r['current_mv']:,.0f}; requested ${r['desired_mv']:,.0f}."
                  for r in a["related"]]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def neighborhood_lines(subject: dict, chars: dict, a: dict) -> list[str]:
    built = chars.get("char_yrblt")
    age = (f" in buildings built within {AGE_TOLERANCE_YEARS} years of mine "
           f"({int(float(built))})") if built else ""
    lines = [
        f"Arm's-length condominium sales within {SEARCH_RADIUS_MILES} miles in my Assessor "
        f"neighborhood ({subject['neighborhood_code']}){age}, outside my building: the "
        "Assessor's current values as a share of sale price, by year of sale, compared with "
        "my building's sales in the same year:",
        "",
    ]
    for _, row in a["matched_sales"].iterrows():
        yr = row["sale_date"].year
        lines.append(
            f"* {yr}: nearby sales median {row['nbhd_ratio']:.0%} "
            f"({int(a['nbhd_by_year'].at[yr, 'count'])} sales); my building's "
            f"{row['sale_date']:%b %Y} sale of {row['units']}: {row['assessment_to_sale_ratio']:.0%}")
    lines.append("")
    return lines


def condo_reasons(kinds: set[str]) -> list[tuple[str, str]]:
    """The filer's "Reason(s) for Appeal" checkboxes, with their Explain text."""
    reasons = []
    if "overvaluation" in kinds:
        reasons.append(("Overvaluation", CONDO_OVERVALUATION_EXPLANATION))
    if kinds & {"in_building", "neighborhood_uniformity"}:
        text = CONDO_IN_BUILDING_EXPLANATION if "in_building" in kinds else CONDO_UNIFORMITY_EXPLANATION
        reasons.append(("Lack of Uniformity/Comparables", text))
    return reasons


def write_condo_filing_prompt(path: Path, subject: dict, a: dict, out_dir: Path, slug: str,
                              wrote_neighborhood: bool, decision=None) -> Path:
    kinds = {c["kind"] for c in a["cases"]}
    attachments = [
        ("Appeal Narrative", out_dir / f"{slug}-appeal-narrative.pdf"),
        ("Comparable Property PIN(s)", out_dir / f"{slug}-comparable-pins.txt"),
        ("a supporting-documents or \"other\" slot", out_dir / f"{slug}-building-sales.csv"),
    ]
    if "neighborhood_uniformity" in kinds and wrote_neighborhood:
        attachments.append(("a supporting-documents or \"other\" slot",
                            out_dir / f"{slug}-neighborhood-sales.csv"))
    notes = ["This PIN is a condominium unit or parking space. The Assessor values the whole "
             "building and splits it by ownership share, so the evidence is about the "
             "building, not square footage."]
    unitno = subject.get("UNITNO")
    unit = f" unit {unitno}" if unitno and unitno not in subject["street_address"] else ""
    return write_filing_prompt(path, FilingPlan(
        pin_dash=subject["PIN14_dash"],
        address=f"{subject['street_address']}{unit}, {subject.get('city_state_zip') or ''}".rstrip(", "),
        year=(decision.year if decision and decision.year
              else assessment_year(subject.get("current_value_desc"))),
        current_market_value=a["current_mv"],
        desired_market_value=round(a["desired_mv"]),
        reasons=condo_reasons(kinds),
        property_use="the condominium option (this is a class 299 residential condominium); "
                     "if there isn't one, ask me",
        attachments=attachments,
        notes=notes,
        filing_type=(decision.filing_type if decision and decision.filing_type else CONDO_FILING),
        additional_pins=[(r["pin_dash"], r["label"], r["current_mv"], round(r["desired_mv"]))
                         for r in a["related"]],
    ))


def condo_research_facts(subject: dict, chars: dict, building: pd.DataFrame,
                         building_sales: pd.DataFrame, a: dict, page_facts: dict,
                         history: list[dict]) -> dict:
    """What the research prompt tells the assistant about a condo PIN."""
    parking = str(chars.get("is_parking_space")).lower() == "true"
    built = pd.to_numeric(chars.get("char_yrblt"), errors="coerce")
    return {
        "today": str(pd.Timestamp.now().date()),
        "pin": subject["PIN14_dash"],
        "property": {
            "class": subject["BCLASS"],
            "kind": "deeded condominium parking space" if parking else "residential condominium unit",
            "township": subject.get("township_name"),
            "assessor_neighborhood": subject.get("neighborhood_code"),
            "tax_code": page_facts.get("tax_code"),
            "year_built": None if pd.isna(built) else int(built),
            "units_in_building": a["n_units"], "pins_in_building": len(building),
            "ownership_share_percent": round(a["share"] * 100, 4),
        },
        "current_assessment": {
            "tax_year": int(chars["year"]), "stage": subject.get("current_value_desc"),
            "market_value": a["current_mv"], "assessed_value": subject["CURRENTVALUE_TOTAL"],
            "assessor_value_of_whole_building": a["assessor_building_value"],
        },
        "other_pins_on_this_appeal": [{"pin": r["pin_dash"], "label": r["label"],
                                       "market_value": r["current_mv"]} for r in a["related"]],
        "tool_analysis": {
            "arguments_found": [research.CONDO_CASE_ARGUMENTS[c["kind"]] for c in a["cases"]],
            "recommended": a["recommended"],
            "desired_market_value": round(a["desired_mv"]) if a["recommended"] else None,
            "weak_at_board_of_review": a["weak_at_bor"],
            "sales_in_building_above_assessment": a["sales_above_assessment"],
            "building_sales": [
                {"date": str(r["sale_date"].date()), "price": r["sale_price"],
                 "ownership_share_percent": round(r["ownership_share"] * 100, 4),
                 "implied_building_value": round(r["implied_building_value"]),
                 "assessor_value_as_share_of_price": round(r["assessment_to_sale_ratio"], 3)}
                for _, r in building_sales.iterrows()],
            "nearby_buildings_relative_assessment": (round(a["relative_ratio"], 3)
                                                     if "relative_ratio" in a else None),
        },
        "exemptions_by_year": page_facts.get("exemptions"),
        "next_reassessment": page_facts.get("next_reassessment"),
        "building_appeal_history": history,
    }


def context_lines(page_facts: dict, history: list[dict], n_pins: int) -> list[str]:
    """Background for the person filing: exemptions and the building's own
    appeal record. Not evidence, so it stays out of the narrative."""
    lines = []
    if history:
        lines += ["", "=== Your building's appeal history ===", ""]
        lines += research.history_lines(history, n_pins)
        if any(h["pins"] == n_pins and h["represented"] for h in history):
            lines += ["",
                      "Every PIN in the building has been appealed together by an attorney or tax "
                      "representative -- usually for the condo association. Ask the association "
                      "whether it's appealing this year before filing on your own: your appeal "
                      "would sit beside theirs, on the same evidence."]
    if page_facts.get("exemptions"):
        lines += ["", "=== Exemptions on this PIN (from the Assessor's PIN page) ===", ""]
        lines += research.exemption_lines(page_facts["exemptions"])
        latest = page_facts["exemptions"][max(page_facts["exemptions"])]
        if latest.get("Homeowner") != "Yes":
            lines += ["", "No homeowner exemption in the latest year. If this is your home, "
                          "applying for it is often worth more than an appeal."]
    if page_facts.get("next_reassessment"):
        lines += ["", f"Next scheduled reassessment: {page_facts['next_reassessment']}."]
    return lines


def build_condo_form_answers(subject: dict, chars: dict, building_sales: pd.DataFrame,
                             a: dict, percentile: float) -> str:
    lines = ["=== Cook County online Appeal Application: suggested answers ===", ""]
    if not a["recommended"]:
        lines += [
            "RECOMMENDATION: don't file a market-value appeal for this PIN this year.",
            "",
            "The county's own data doesn't support a lower value:",
        ]
        if building_sales.empty:
            lines.append(f"  * no arm's-length sales in the building in the last "
                         f"{CONDO_SALE_LOOKBACK_YEARS} years to argue from;")
        else:
            lines.append(
                f"  * {len(building_sales)} sale(s) in the building imply a median building value of "
                f"${a['median_implied_building_value']:,.0f}, versus the Assessor's "
                f"${a['assessor_building_value']:,.0f};")
        if a.get("building_median_per_1pct"):
            lines.append(
                f"  * this PIN is assessed at ${a['my_per_1pct']:,.0f} per 1% of ownership, in line "
                f"with the building's median of ${a['building_median_per_1pct']:,.0f};")
        if "relative_ratio" in a:
            lines.append(
                f"  * compared with nearby condo sales from the same years, this building is "
                f"assessed {a['relative_ratio'] - 1:+.0%} relative to sale price -- within normal "
                "variation.")
        elif a.get("n_nbhd_sales") is not None:
            lines.append("  * not enough nearby condo sales in the same years to compare.")
        if a["sales_above_assessment"]:
            lines += [
                "",
                "CAUTION: sales in this building came in ABOVE the Assessor's value. The Board of "
                "Review can see the same sales and has the power to raise an assessment, so an "
                "appeal based on value invites that risk.",
            ]
        lines += [
            "",
            "An appeal could still be worth it only for something the county's data can't see "
            "(e.g. damage or a defect that lowers this unit's value), backed by your own "
            "documentation -- photos, repair estimates, an appraisal.",
        ]
        return "\n".join(lines)

    percentile_label = "median" if percentile == 50 else f"{percentile:g}th percentile"
    kinds = {c["kind"] for c in a["cases"]}
    if a.get("weak_at_bor"):
        lines += [
            "RECOMMENDATION: possible, but WEAK. The only argument is that nearby condo buildings "
            "are assessed lower relative to their sales. The Board of Review's appeal checklist "
            "bases condo appeals on sales in your own building (or an appraisal when there are "
            f"few), and allows a uniformity analysis only for buildings of "
            f"{BOR_CONDO_UNIFORMITY_MAX_UNITS} units or fewer; this building has {a['n_units']}. "
            "Expect the Board to reject this argument. The Assessor may weigh it differently. "
            "A professional appraisal is the stronger route if you think the unit is overvalued.",
            f"  (checklist: {BOR_CHECKLIST_URL})",
            "",
        ]
    lines += [
        f"Fair Market Value (shown by the county, read-only): ${a['current_mv']:,.0f}",
        "",
        f"Desired Market Value: ${a['desired_mv']:,.0f}",
        "  (the lowest value the arguments below support"
        + (f"; building sales use the {percentile_label} of implied building values, "
           "set with --target-percentile" if "overvaluation" in kinds else "")
        + ". Round it to a number you're comfortable arguing for.)",
        "",
    ]
    reasons = condo_reasons(kinds)
    lines.append("Reason(s) for Appeal: check " + " and ".join(f'"{r}"' for r, _ in reasons))
    lines.append("")
    for reason, text in reasons:
        lines += [f"Explain '{reason}' (max {FORM_TEXT_FIELD_MAX_CHARS} chars, paste exactly):",
                  f'  "{text}"', ""]
    if a["sales_above_assessment"]:
        lines += [
            "CAUTION: sales in this building came in ABOVE the Assessor's value, and the Board "
            "of Review can raise an assessment as well as lower it. The case here rests on "
            "comparison with other buildings, not on this building's own sales, and the Board "
            "will weigh those sales.",
            "",
        ]
    lines += [
        "Put the evidence in the Attachments tab: -appeal-narrative.pdf for the narrative, "
        "-comparable-pins.txt for 'Comparable Property PIN(s)' (the sold PINs in your building), "
        "and -building-sales.csv as a sales analysis of the building"
        + (", plus -neighborhood-sales.csv for the nearby sales compared against."
           if "neighborhood_uniformity" in kinds else "."),
        "",
        "How is the Subject Property used?: choose the condominium option (class 299 is a "
        "residential condominium).",
        "Field Check Request: No.",
        "",
        f"Which filer: the Assessor's \"{CONDO_FILING}\" filing type (under Available Filings), "
        "not the Residential one. Check the Close Date shown for your township before starting: "
        "the site keeps offering \"Start Filing\" after it has passed.",
        "",
    ]
    if a["related"]:
        lines.append("Put these PINs of the same property on the same appeal (Additional PINs):")
        lines += [f"  {r['pin_dash']} ({r['label']}): Fair Market Value ${r['current_mv']:,.0f}, "
                  f"Desired ${r['desired_mv']:,.0f}" for r in a["related"]]
        return "\n".join(lines)
    lines += [
        "If you own a deeded parking space (or a unit) in the same building on a separate PIN, "
        "rerun with --with-pin <that PIN> so it goes on the same appeal: the Board of Review "
        "wants all PINs of one property on one complaint, and the same building evidence "
        "applies to each.",
    ]
    return "\n".join(lines)


def build_condo_pins_list(pin_dash: str, building: pd.DataFrame,
                          building_sales: pd.DataFrame) -> str:
    lines = [f"Comparable Property PINs -- Subject PIN {pin_dash}", ""]
    sold = [p for ps in building_sales["pins"] for p in ps] if not building_sales.empty else []
    if not sold:
        lines.append("(No sales in the building to cite -- see appeal-notes.txt.)")
        return "\n".join(lines)
    by_pin = building.set_index("pin")
    for i, pin in enumerate(dict.fromkeys(sold)):
        if i >= MAX_COMPARABLE_PINS:
            break
        row = by_pin.loc[pin]
        lines.append(f"{i + 1}. {row['PIN14_dash']}  {row['street_address']} (unit {row['UNITNO']})")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def related_pins(subject: dict, building: pd.DataFrame, a: dict, raw_pins: list[str]) -> list[dict]:
    """Other PINs of the same property (a deeded parking space, say), to file
    on the same appeal. Every PIN in a condominium shares the building's
    value, so each gets the subject's requested reduction in proportion."""
    factor = a["desired_mv"] / a["current_mv"] if a["recommended"] else 1.0
    by_pin = building.set_index("pin")
    related = []
    for raw in raw_pins:
        try:
            pin14 = normalize_pin(raw).replace("-", "")
        except ValueError as e:
            print(f"  warning: --with-pin {raw}: {e}; ignoring it", file=sys.stderr)
            continue
        if pin14 == subject["PIN14"] or pin14 in {r["pin"] for r in related}:
            continue
        if pin14 not in by_pin.index:
            print(f"  warning: --with-pin {raw} isn't in this condominium; ignoring it",
                  file=sys.stderr)
            continue
        row = by_pin.loc[pin14]
        kind = "parking space" if row["is_parking_space"] else "unit"
        current = row["CURRENTVALUE_TOTAL"] / RESIDENTIAL_ASSESSMENT_LEVEL
        related.append({
            "pin": pin14, "pin_dash": row["PIN14_dash"], "share": row["proration_rate"],
            "label": f"{kind} {row['UNITNO']}" if pd.notna(row["UNITNO"]) and row["UNITNO"] else kind,
            "current_mv": current, "desired_mv": current * factor,
        })
    return related


def run_condo(source: dict, args) -> None:
    subject = dict(source["attributes"])
    print(f"Class {subject['BCLASS']} condominium PIN: using building sales and ownership shares.")
    chars = fetch_condo_characteristics(subject["PIN14"])
    year = int(chars["year"])

    print("Loading every PIN in the condominium...")
    building = fetch_building_pins(chars)
    print("Checking sales in the building (Assessor - Parcel Sales)...")
    building_sales = fetch_building_sales(building, year)

    nbhd_sales = None
    page_facts, history = {}, []
    if not args.no_enrich:
        print("Reading exemptions from the Assessor's PIN page...")
        page_facts = research.fetch_assessor_page_facts(subject["PIN14"])
        try:
            print("Checking the building's appeal history (Assessor and Board of Review)...")
            history = research.fetch_building_appeal_history(building["pin"].tolist())
        except requests.RequestException as e:
            print(f"  warning: building appeal history lookup failed ({e}), continuing without it",
                  file=sys.stderr)
        try:
            print("Checking nearby condo sales for a neighborhood comparison...")
            built = pd.to_numeric(chars.get("char_yrblt"), errors="coerce")
            nbhd_sales = fetch_neighborhood_sales(subject, set(building["pin"]), year,
                                                  None if pd.isna(built) else built)
        except requests.RequestException as e:
            print(f"  warning: neighborhood sales lookup failed ({e}), continuing without it",
                  file=sys.stderr)
        try:
            print("Checking prior appeal outcomes (Board of Review Appeal Decision History)...")
            appeals = fetch_appeal_history([subject["PIN14"]])
            if not appeals.empty:
                subject.update(appeals.iloc[0].to_dict())
        except requests.RequestException as e:
            print(f"  warning: appeal history lookup failed ({e}), continuing without it",
                  file=sys.stderr)

    a = analyze(subject, building, building_sales, nbhd_sales, args.target_percentile)
    decision = None
    research_data = getattr(args, "research_data", None)
    if research_data:
        decision = research.apply_research(
            research_data, arguments=[research.CONDO_CASE_ARGUMENTS[c["kind"]] for c in a["cases"]],
            recommended=a["recommended"], current_mv=a["current_mv"],
            desired_mv=a.get("desired_mv", a["current_mv"]),
            accept_lower_value=getattr(args, "accept_research_value", False))
        if a["recommended"]:
            a["desired_mv"] = decision.desired_mv
    a["related"] = related_pins(subject, building, a, getattr(args, "with_pin", None) or [])
    if decision and decision.annual_savings is not None and a["related"]:
        extra = sum(decision.savings(r["current_mv"] - r["desired_mv"]) for r in a["related"])
        decision.annual_savings += extra
        decision.notes.append(f"With the other PIN(s) on this appeal: about "
                              f"${decision.annual_savings:,.0f} a year in all.")

    out_dir = Path(args.out_dir) if args.out_dir else Path("output") / assessment_year(
        subject.get("current_value_desc"))
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = subject["PIN14"]
    pin_dash = subject["PIN14_dash"]

    my = {k: v for k, v in subject.items() if k not in ("BLDGSQFT", "BLDGAGE")}
    my.update({"ownership_share": a["share"], "is_parking_space": chars.get("is_parking_space"),
               "year_built": chars.get("char_yrblt")})
    pd.DataFrame([my]).to_csv(out_dir / f"{slug}-my-property.csv", index=False)
    building.to_csv(out_dir / f"{slug}-building-units.csv", index=False)
    sales_out = building_sales.copy()
    if not sales_out.empty:
        sales_out["pins"] = sales_out["pins"].str.join(" ")
    sales_out.to_csv(out_dir / f"{slug}-building-sales.csv", index=False)
    written = [f"{slug}-my-property.csv", f"{slug}-building-units.csv", f"{slug}-building-sales.csv"]
    if nbhd_sales is not None:
        n_out = nbhd_sales.copy()
        if not n_out.empty:
            n_out["pins"] = n_out["pins"].str.join(" ")
        n_out.to_csv(out_dir / f"{slug}-neighborhood-sales.csv", index=False)
        written.append(f"{slug}-neighborhood-sales.csv")

    narrative = build_condo_narrative(subject, chars, building, building_sales, nbhd_sales, a)
    (out_dir / f"{slug}-appeal-notes.txt").write_text(narrative)
    form_answers = build_condo_form_answers(subject, chars, building_sales, a, args.target_percentile)
    form_answers = "\n".join([form_answers] + context_lines(page_facts, history, len(building)))
    if decision:
        review = research.review_text(decision, research_data)
        (out_dir / f"{slug}-research-review.txt").write_text(review + "\n")
        written.append(f"{slug}-research-review.txt")
        form_answers = review + "\n\n" + form_answers
    (out_dir / f"{slug}-appeal-form-answers.txt").write_text(form_answers + "\n")
    (out_dir / f"{slug}-comparable-pins.txt").write_text(
        build_condo_pins_list(pin_dash, building, building_sales) + "\n")
    written += [f"{slug}-appeal-notes.txt", f"{slug}-appeal-form-answers.txt",
                f"{slug}-comparable-pins.txt"]

    photo_rows = []
    if not args.no_photos:
        print("Fetching the building photo for the narrative PDF...")
        # Unit PINs often have no photo of their own; the building's base
        # parcel (PIN10 + 0000) sometimes does.
        photo = fetch_ground_photo(subject["PIN14"]) or fetch_ground_photo(subject["PIN14"][:10] + "0000")
        photo_rows.append((f"Subject: {pin_dash} ({subject['street_address']})", photo))
    build_narrative_pdf(out_dir / f"{slug}-appeal-narrative.pdf", pin_dash, narrative, photo_rows)
    written.append(f"{slug}-appeal-narrative.pdf")
    research.write_research_prompt(
        out_dir / f"{slug}-research-prompt.md",
        condo_research_facts(subject, chars, building, building_sales, a, page_facts, history))
    written.append(f"{slug}-research-prompt.md  <- paste into any chat assistant with web "
                   "access; save its JSON reply and rerun with --research")
    if a["recommended"] and (decision is None or decision.allow_filing_prompt):
        write_condo_filing_prompt(out_dir / f"{slug}-claude-filing-prompt.md", subject, a,
                                  out_dir, slug, nbhd_sales is not None, decision)
        written.append(f"{slug}-claude-filing-prompt.md  <- paste into Claude Desktop to fill in "
                       "the filer in Chrome")
    else:
        remove_stale_prompt(out_dir / f"{slug}-claude-filing-prompt.md",
                            "this run doesn't support filing")
    for r in a["related"]:
        remove_stale_prompt(out_dir / f"{r['pin']}-claude-filing-prompt.md",
                            f"{r['pin_dash']} is on {pin_dash}'s appeal now; filing it "
                            "separately would file it twice")

    print(f"\n{len(building)} PINs in the condominium; {len(building_sales)} arm's-length "
          f"sale(s) in the building since {year - CONDO_SALE_LOOKBACK_YEARS}"
          + (f"; {len(nbhd_sales)} nearby condo sale(s)." if nbhd_sales is not None else "."))
    print("\nWrote:\n" + "\n".join(f"  {out_dir / f}" for f in written))
    print(f"\n{form_answers}")
    print(f"\n{narrative}")
