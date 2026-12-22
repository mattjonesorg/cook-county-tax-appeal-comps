"""Unit tests for condo.py. Every county response here is made up: a five-PIN
test building (three units, two parking spaces) assessed at a uniform $1,000
of assessed value per 1% of ownership, i.e. $1,000,000 for the building."""
import argparse
import sys

import pandas as pd
import pytest
import requests

import condo
from conftest import FakeResponse, jpeg_bytes

PIN10 = "9902002002"
SUBJECT = f"{PIN10}1001"
UNIT_B = f"{PIN10}1002"
UNIT_C = f"{PIN10}1003"
PARK_1 = f"{PIN10}1004"
PARK_2 = f"{PIN10}1005"


def dash(pin14):
    return f"{pin14[0:2]}-{pin14[2:4]}-{pin14[4:7]}-{pin14[7:10]}-{pin14[10:14]}"


def make_building(per_1pct=None):
    """What fetch_building_pins returns for the test building."""
    rows = [
        (SUBJECT, "1A", 0.30, False), (UNIT_B, "1B", 0.30, False), (UNIT_C, "2A", 0.38, False),
        (PARK_1, "P1", 0.01, True), (PARK_2, "P2", 0.01, True),
    ]
    per_1pct = per_1pct or {}
    df = pd.DataFrame([{
        "pin": pin, "pin10": PIN10, "proration_rate": rate, "is_parking_space": parking,
        "is_common_area": False, "PIN14_dash": dash(pin), "PIN10": PIN10, "UNITNO": unit,
        "street_address": f"100 TEST ST {unit}",
        "CURRENTVALUE_TOTAL": per_1pct.get(pin, 1000) * rate * 100,
        "latitude": 41.9, "longitude": -87.6,
    } for pin, unit, rate, parking in rows])
    df["assessed_per_1pct"] = df["CURRENTVALUE_TOTAL"] / (df["proration_rate"] * 100)
    return df


def make_building_sales(building, sales):
    """sales: list of (date, pins, price) -> what fetch_building_sales returns."""
    by_pin = building.set_index("pin")
    rows = []
    for i, (date, pins, price) in enumerate(sales):
        share = sum(by_pin.at[p, "proration_rate"] for p in pins)
        mv = sum(by_pin.at[p, "CURRENTVALUE_TOTAL"] for p in pins) / 0.10
        rows.append({
            "doc_no": f"D{i}", "sale_date": pd.Timestamp(date), "sale_price": price,
            "pins": list(pins), "n_pins": len(pins),
            "units": ", ".join(by_pin.at[p, "UNITNO"] for p in pins),
            "ownership_share": share, "assessor_market_value": mv,
            "implied_building_value": price / share, "assessment_to_sale_ratio": mv / price,
        })
    return pd.DataFrame(rows)


def make_nbhd_sales(ratios_by_year):
    """{year: [ratio, ...]} -> neighborhood sales with those assessment ratios."""
    rows = []
    for year, ratios in ratios_by_year.items():
        for i, r in enumerate(ratios):
            rows.append({"sale_date": pd.Timestamp(f"{year}-06-01"), "sale_price": 100000.0,
                         "assessor_market_value": 100000.0 * r, "assessment_to_sale_ratio": r,
                         "pins": [f"9903003003{year % 100:02d}{i:02d}"]})
    return pd.DataFrame(rows)


def subject_attrs(**overrides):
    attrs = {
        "PIN14": SUBJECT, "PIN14_dash": dash(SUBJECT), "street_address": "100 TEST ST 1A",
        "UNITNO": "1A", "BCLASS": "299", "CURRENTVALUE_TOTAL": 30000.0,
        "current_value_desc": "2026 Assessor Certified", "neighborhood_code": "99001",
        "latitude": 41.9, "longitude": -87.6, "city_state_zip": "CHICAGO, 60600",
    }
    attrs.update(overrides)
    return attrs


CHARS = {"pin": SUBJECT, "pin10": PIN10, "year": "2026", "tieback_key_pin": SUBJECT,
         "char_yrblt": "2010.0", "is_parking_space": False}


# --- small helpers -----------------------------------------------------------

def test_is_condo():
    assert condo.is_condo({"BCLASS": "299"})
    assert not condo.is_condo({"BCLASS": "203"})


def test_explanations_fit_the_filers_40_character_box():
    for text in (condo.CONDO_OVERVALUATION_EXPLANATION, condo.CONDO_UNIFORMITY_EXPLANATION,
                 condo.CONDO_IN_BUILDING_EXPLANATION):
        assert len(text) <= 40


def test_distance_miles():
    assert condo._distance_miles(41.0, -87.0, 41.0, -87.0) == 0
    assert condo._distance_miles(41.0, -87.0, 42.0, -87.0) == pytest.approx(69.0)


# --- fetch_condo_characteristics ---------------------------------------------

def test_fetch_condo_characteristics_returns_latest_row(http_get):
    http_get.queue(FakeResponse([CHARS]))
    assert condo.fetch_condo_characteristics(SUBJECT) == CHARS
    assert http_get.calls[0][1]["params"]["$order"] == "year DESC"


def test_fetch_condo_characteristics_without_a_row_explains(http_get):
    http_get.queue(FakeResponse([]))
    with pytest.raises(ValueError, match="ownership share is unknown"):
        condo.fetch_condo_characteristics(SUBJECT)


# --- fetch_parcel_values -----------------------------------------------------

def test_fetch_parcel_values_batches_and_fills_missing_columns(http_post):
    pins = [f"p{i}" for i in range(250)]
    http_post.queue(
        FakeResponse({"features": [{"attributes": {"PIN14": "p0", "CURRENTVALUE_TOTAL": 5}}]}),
        FakeResponse({"features": [{"attributes": {"PIN14": "p0", "CURRENTVALUE_TOTAL": 5}}]}),
    )
    df = condo.fetch_parcel_values(pins)
    assert len(http_post.calls) == 2           # 200 + 50
    assert len(df) == 1                         # de-duplicated
    assert df.at[0, "UNITNO"] is None           # column the layer didn't send
    assert "PIN14 IN ('p200'" in http_post.calls[1][1]["data"]["where"]


def test_fetch_parcel_values_with_no_pins():
    assert condo.fetch_parcel_values([]).empty


def test_fetch_parcel_values_raises_on_api_error(http_post):
    http_post.queue(FakeResponse({"error": "bad"}))
    with pytest.raises(RuntimeError):
        condo.fetch_parcel_values(["p1"])


# --- fetch_building_pins -----------------------------------------------------

def building_values_frame():
    b = make_building()
    return b[["pin", "PIN14_dash", "PIN10", "UNITNO", "street_address", "CURRENTVALUE_TOTAL",
              "latitude", "longitude"]].rename(columns={"pin": "PIN14"})


def test_fetch_building_pins_groups_by_tieback_and_sums_cards(http_get, monkeypatch):
    http_get.queue(FakeResponse([
        {"pin": SUBJECT, "pin10": PIN10, "card_proration_rate": "0.20", "is_parking_space": False},
        {"pin": SUBJECT, "pin10": PIN10, "card_proration_rate": "0.10"},
        {"pin": UNIT_B, "pin10": PIN10, "card_proration_rate": "0.30"},
        {"pin": UNIT_C, "pin10": PIN10, "card_proration_rate": "0.38"},
        {"pin": PARK_1, "pin10": PIN10, "card_proration_rate": "0.01", "is_parking_space": True},
        {"pin": PARK_2, "pin10": PIN10, "card_proration_rate": "0.01", "is_parking_space": True},
    ]))
    monkeypatch.setattr(condo, "fetch_parcel_values", lambda pins: building_values_frame())
    df = condo.fetch_building_pins(CHARS).set_index("pin")
    assert http_get.calls[0][1]["params"]["tieback_key_pin"] == SUBJECT
    assert df.at[SUBJECT, "proration_rate"] == pytest.approx(0.30)
    assert bool(df.at[PARK_1, "is_parking_space"]) and not bool(df.at[SUBJECT, "is_parking_space"])
    assert not df["is_common_area"].any()
    assert df.at[SUBJECT, "assessed_per_1pct"] == pytest.approx(1000)


def test_fetch_building_pins_falls_back_to_pin10(http_get, monkeypatch):
    http_get.queue(FakeResponse([{"pin": SUBJECT, "pin10": PIN10, "card_proration_rate": "1.0"}]))
    monkeypatch.setattr(condo, "fetch_parcel_values", lambda pins: building_values_frame())
    condo.fetch_building_pins({**CHARS, "tieback_key_pin": None})
    assert http_get.calls[0][1]["params"]["pin10"] == PIN10


# --- sales -------------------------------------------------------------------

def test_fetch_sales_applies_arms_length_filters_and_parses(http_get):
    http_get.queue(FakeResponse([
        {"pin": SUBJECT, "sale_date": "2025-01-01T00:00:00.000", "sale_price": "300000.0",
         "doc_no": "D1"},
    ]))
    df = condo._fetch_sales("pin = 'x'")
    where = http_get.calls[0][1]["params"]["$where"]
    assert "sale_filter_same_sale_within_365 = false" in where
    assert df.at[0, "sale_price"] == 300000.0
    assert df.at[0, "num_parcels_sale"] == 1    # missing -> one parcel


def test_fetch_sales_with_no_rows(http_get):
    http_get.queue(FakeResponse([]))
    assert condo._fetch_sales("x").empty


def sale_row(pin, doc, price=300000.0, date="2025-03-01", n=1):
    return {"pin": pin, "doc_no": doc, "sale_price": price,
            "sale_date": pd.Timestamp(date), "num_parcels_sale": n}


def test_group_sales_by_deed_collapses_unit_and_parking():
    deeds = condo.group_sales_by_deed(pd.DataFrame([
        sale_row(SUBJECT, "D1", n=2), sale_row(PARK_1, "D1", n=2), sale_row(UNIT_B, "D2"),
    ]))
    by_doc = deeds.set_index("doc_no")
    assert by_doc.at["D1", "pins"] == sorted([SUBJECT, PARK_1])
    assert by_doc.at["D1", "sale_price"] == 300000.0
    assert by_doc.at["D2", "n_pins"] == 1


def test_group_sales_by_deed_drops_deeds_with_unseen_pins():
    deeds = condo.group_sales_by_deed(pd.DataFrame([sale_row(SUBJECT, "D1", n=3)]))
    assert deeds.empty


def test_group_sales_by_deed_without_doc_no_keeps_sales_apart():
    deeds = condo.group_sales_by_deed(pd.DataFrame([
        sale_row(SUBJECT, None, date="2024-01-01"), sale_row(UNIT_B, None, date="2024-01-01"),
    ]))
    assert len(deeds) == 2


def test_group_sales_by_deed_empty():
    assert condo.group_sales_by_deed(pd.DataFrame()).empty


def test_fetch_building_sales_implies_building_value(monkeypatch):
    building = make_building()
    monkeypatch.setattr(condo, "_fetch_sales", lambda where: pd.DataFrame([
        sale_row(UNIT_B, "D1", price=341000.0, n=2), sale_row(PARK_1, "D1", price=341000.0, n=2),
        sale_row(UNIT_C, "D2", n=2), sale_row("99999999999999", "D2", n=2),  # crosses buildings
    ]))
    sales = condo.fetch_building_sales(building, 2026)
    assert len(sales) == 1
    row = sales.iloc[0]
    assert row["units"] == "1B, P1"
    assert row["ownership_share"] == pytest.approx(0.31)
    assert row["implied_building_value"] == pytest.approx(1_100_000)
    assert row["assessment_to_sale_ratio"] == pytest.approx(310000 / 341000)


def test_fetch_building_sales_none(monkeypatch):
    monkeypatch.setattr(condo, "_fetch_sales", lambda where: pd.DataFrame())
    assert condo.fetch_building_sales(make_building(), 2026).empty


def test_fetch_building_sales_uses_lookback_window(monkeypatch):
    seen = []
    monkeypatch.setattr(condo, "_fetch_sales", lambda where: seen.append(where) or pd.DataFrame())
    condo.fetch_building_sales(make_building(), 2026)
    assert "year >= 2023" in seen[0]


def test_fetch_year_built_batches(http_get):
    http_get.queue(FakeResponse([{"pin10": "a", "year_built": "2001.0"}]), FakeResponse([]))
    df = condo.fetch_year_built([f"p{i}" for i in range(201)], 2026)
    assert len(http_get.calls) == 2
    assert df.at[0, "year_built"] == 2001.0


def test_fetch_year_built_with_nothing():
    assert list(condo.fetch_year_built([], 2026).columns) == ["pin10", "year_built"]


def test_fetch_neighborhood_sales_filters_building_distance_and_age(monkeypatch):
    near_new, near_old, far, mine = "88000000011001", "88000000021001", "88000000031001", SUBJECT
    monkeypatch.setattr(condo, "_fetch_sales", lambda where: pd.DataFrame([
        sale_row(near_new, "N1", price=200000.0), sale_row(near_old, "N2"),
        sale_row(far, "N3"), sale_row(mine, "N4"), sale_row("88000000041001", "N5"),  # no value
    ]))
    monkeypatch.setattr(condo, "fetch_parcel_values", lambda pins: pd.DataFrame([
        {"PIN14": near_new, "street_address": "A", "CURRENTVALUE_TOTAL": 18000,
         "latitude": 41.9, "longitude": -87.6},
        {"PIN14": near_old, "street_address": "B", "CURRENTVALUE_TOTAL": 18000,
         "latitude": 41.9, "longitude": -87.6},
        {"PIN14": far, "street_address": "C", "CURRENTVALUE_TOTAL": 18000,
         "latitude": 42.9, "longitude": -87.6},
    ]))
    monkeypatch.setattr(condo, "fetch_year_built", lambda pin10s, year: pd.DataFrame(
        {"pin10": ["8800000001", "8800000002"], "year_built": [2012.0, 1920.0]}))
    df = condo.fetch_neighborhood_sales(subject_attrs(), {mine}, 2026, 2010.0)
    assert df["pins"].tolist() == [[near_new]]
    assert df.at[0, "assessment_to_sale_ratio"] == pytest.approx(0.9)

    unfiltered = condo.fetch_neighborhood_sales(subject_attrs(), {mine}, 2026, None)
    assert len(unfiltered) == 2


def test_fetch_neighborhood_sales_none(monkeypatch):
    monkeypatch.setattr(condo, "_fetch_sales", lambda where: pd.DataFrame(
        columns=["pin", "sale_date", "sale_price", "doc_no", "num_parcels_sale"]))
    assert condo.fetch_neighborhood_sales(subject_attrs(), set(), 2026, 2010.0).empty


# --- analyze -----------------------------------------------------------------

def test_analyze_uniform_building_with_high_sales_is_not_recommended():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = condo.analyze(subject_attrs(), b, sales, None, 25)
    assert a["cases"] == []
    assert a["recommended"] is False
    assert a["sales_above_assessment"] is True
    assert a["assessor_building_value"] == pytest.approx(1_000_000)


def test_analyze_overvaluation_from_low_sales():
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B], 240000.0),
                                    ("2025-02-01", [UNIT_C], 342000.0)])  # 800k and 900k implied
    a = condo.analyze(subject_attrs(), b, sales, None, 50)
    case = a["cases"][0]
    assert case["kind"] == "overvaluation"
    assert case["target_building_value"] == pytest.approx(850_000)
    assert a["desired_mv"] == pytest.approx(255_000)
    assert a["recommended"] and not a["sales_above_assessment"]


def test_analyze_in_building_nonuniformity():
    b = make_building(per_1pct={SUBJECT: 1100})
    a = condo.analyze(subject_attrs(CURRENTVALUE_TOTAL=33000.0), b, b.iloc[0:0], None, 25)
    assert [c["kind"] for c in a["cases"]] == ["in_building"]
    assert a["desired_mv"] == pytest.approx(300_000)


def test_analyze_neighborhood_uniformity_matches_sale_years():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0),   # ratio 0.909
                                    ("2023-04-01", [UNIT_C], 380000.0)])  # 2023: too few nearby
    nbhd = make_nbhd_sales({2025: [0.80] * 5, 2023: [0.95] * 4})
    a = condo.analyze(subject_attrs(), b, sales, nbhd, 25)
    assert list(a["nbhd_by_year"].index) == [2025]
    assert len(a["matched_sales"]) == 1
    assert a["relative_ratio"] == pytest.approx((300000 / 330000) / 0.80)
    assert a["cases"][0]["kind"] == "neighborhood_uniformity"
    assert a["desired_mv"] == pytest.approx(300000 / a["relative_ratio"])


def test_analyze_neighborhood_within_margin_is_no_case():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = condo.analyze(subject_attrs(), b, sales, make_nbhd_sales({2025: [0.90] * 5}), 25)
    assert a["cases"] == [] and "relative_ratio" in a


def test_analyze_neighborhood_without_matching_years():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = condo.analyze(subject_attrs(), b, sales, make_nbhd_sales({2024: [0.8] * 5}), 25)
    assert "relative_ratio" not in a and a["n_nbhd_sales"] == 5


def test_analyze_with_no_nearby_sales():
    """fetch_neighborhood_sales returns a frame without ratio columns when
    nothing sold nearby."""
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = condo.analyze(subject_attrs(), b, sales, condo.group_sales_by_deed(pd.DataFrame()), 25)
    assert a["n_nbhd_sales"] == 0 and "relative_ratio" not in a


def test_analyze_single_pin_building():
    b = make_building().iloc[[0]]
    a = condo.analyze(subject_attrs(), b, b.iloc[0:0], None, 25)
    assert a["building_median_per_1pct"] is None


# --- writing -----------------------------------------------------------------

def analysis(b, sales, nbhd=None, subject=None, percentile=25):
    return condo.analyze(subject or subject_attrs(), b, sales, nbhd, percentile)


def test_describe_subject_unit_and_parking():
    b = make_building()
    a = analysis(b, b.iloc[0:0])
    text = condo.describe_subject(subject_attrs(), CHARS, b, a)
    assert "residential condominium unit with a 30.00% ownership share" in text
    assert "3 units and 2 parking spaces (5 PINs, built 2010)" in text
    assert "values the whole condominium at $1,000,000" in text

    parking = condo.describe_subject(subject_attrs(UNITNO=None, current_value_desc=None),
                                     {**CHARS, "is_parking_space": True, "char_yrblt": None}, b, a)
    assert "deeded parking space" in parking
    assert ", unit" not in parking and "built" not in parking
    assert "The Assessor's current value" in parking


def test_narrative_no_sales_with_prior_appeal():
    b = make_building()
    subject = subject_attrs(last_appeal_year=2025.0, last_appeal_result="No Change")
    text = condo.build_condo_narrative(subject, CHARS, b, b.iloc[0:0], None, analysis(b, b.iloc[0:0]))
    assert "last Board of Review appeal was in 2025" in text
    assert "no arm's-length sales in my building" in text


def test_narrative_overvaluation():
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B, PARK_1], 248000.0)])
    text = condo.build_condo_narrative(subject_attrs(), CHARS, b, sales, None, analysis(b, sales))
    assert "Jan 2025: 1B, P1 sold for $248,000 (31.00% of the condominium)" in text
    assert "imply the condominium is worth less" in text


def test_narrative_in_building():
    b = make_building(per_1pct={SUBJECT: 1100})
    subject = subject_attrs(CURRENTVALUE_TOTAL=33000.0)
    text = condo.build_condo_narrative(subject, CHARS, b, b.iloc[0:0], None,
                                       analysis(b, b.iloc[0:0], subject=subject))
    assert "assessed at $1,100 per 1% of ownership" in text


def test_narrative_neighborhood_case_and_context():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    case = condo.build_condo_narrative(subject_attrs(), CHARS, b, sales, None,
                                       analysis(b, sales, make_nbhd_sales({2025: [0.80] * 5})))
    assert "2025: nearby sales median 80% (5 sales)" in case
    assert "assessed about 14% higher than comparable condominiums" in case
    assert "Context" not in case

    context = condo.build_condo_narrative(subject_attrs(), {**CHARS, "char_yrblt": None}, b, sales,
                                          None, analysis(b, sales, make_nbhd_sales({2025: [0.90] * 5})))
    assert "(Context, not an argument for a reduction:)" in context
    assert "built within" not in context


def test_form_answers_not_recommended_lists_reasons_and_caution():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = analysis(b, sales, make_nbhd_sales({2025: [0.90] * 5}))
    text = condo.build_condo_form_answers(subject_attrs(), CHARS, sales, a, 25)
    assert "RECOMMENDATION: don't file" in text
    assert "1 sale(s) in the building imply a median building value of $1,100,000" in text
    assert "in line with the building's median of $1,000" in text
    assert "assessed +1% relative to sale price" in text
    assert "CAUTION" in text


def test_form_answers_not_recommended_without_sales_or_enough_neighbors():
    b = make_building()
    a = analysis(b, b.iloc[0:0], make_nbhd_sales({2025: [0.9]}))
    text = condo.build_condo_form_answers(subject_attrs(), CHARS, b.iloc[0:0], a, 25)
    assert "no arm's-length sales in the building" in text
    assert "not enough nearby condo sales" in text
    assert "CAUTION" not in text


def test_form_answers_overvaluation():
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B], 240000.0)])
    for pct, label in ((50, "median"), (25, "25th percentile")):
        text = condo.build_condo_form_answers(subject_attrs(), CHARS, sales, analysis(b, sales, percentile=pct), pct)
        assert 'check "Overvaluation"' in text
        assert condo.CONDO_OVERVALUATION_EXPLANATION in text
        assert f"building sales use the {label}" in text
        assert "CAUTION" not in text
        assert "neighborhood-sales.csv" not in text


def test_form_answers_in_building_uniformity():
    b = make_building(per_1pct={SUBJECT: 1100})
    subject = subject_attrs(CURRENTVALUE_TOTAL=33000.0)
    text = condo.build_condo_form_answers(subject, CHARS, b.iloc[0:0],
                                          analysis(b, b.iloc[0:0], subject=subject), 25)
    assert condo.CONDO_IN_BUILDING_EXPLANATION in text
    assert "Desired Market Value: $300,000" in text


def test_form_answers_neighborhood_uniformity_with_caution():
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = analysis(b, sales, make_nbhd_sales({2025: [0.80] * 5}))
    text = condo.build_condo_form_answers(subject_attrs(), CHARS, sales, a, 25)
    assert condo.CONDO_UNIFORMITY_EXPLANATION in text
    assert "CAUTION" in text
    assert "plus -neighborhood-sales.csv" in text


def test_pins_list_dedupes_and_caps():
    b = make_building()
    sales = make_building_sales(b, [
        ("2025-01-01", [UNIT_B, PARK_1], 1.0), ("2024-01-01", [UNIT_B], 1.0),
        ("2024-02-01", [UNIT_C, PARK_2], 1.0), ("2023-01-01", [SUBJECT], 1.0),
    ])
    lines = condo.build_condo_pins_list(dash(SUBJECT), b, sales).splitlines()
    numbered = [ln for ln in lines if ln[:1].isdigit()]
    assert len(numbered) == 5
    assert numbered[0] == f"1. {dash(UNIT_B)}  100 TEST ST 1B (unit 1B)"


def test_pins_list_caps_at_six(monkeypatch):
    monkeypatch.setattr(condo, "MAX_COMPARABLE_PINS", 2)
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B, PARK_1, UNIT_C], 1.0)])
    numbered = [ln for ln in condo.build_condo_pins_list("x", b, sales).splitlines() if ln[:1].isdigit()]
    assert len(numbered) == 2


def test_pins_list_without_sales():
    b = make_building()
    assert "No sales in the building" in condo.build_condo_pins_list("x", b, b.iloc[0:0])


# --- run_condo ---------------------------------------------------------------

@pytest.fixture
def condo_run(monkeypatch, tmp_path):
    b = make_building()
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B, PARK_1], 341000.0)])
    monkeypatch.setattr(condo, "fetch_condo_characteristics", lambda pin: CHARS)
    monkeypatch.setattr(condo, "fetch_building_pins", lambda chars: b)
    monkeypatch.setattr(condo, "fetch_building_sales", lambda building, year: sales)
    monkeypatch.setattr(condo, "fetch_neighborhood_sales",
                        lambda subject, pins, year, built: make_nbhd_sales({2025: [0.80] * 5}))
    monkeypatch.setattr(condo, "fetch_appeal_history", lambda pins: pd.DataFrame({
        "PIN14": [SUBJECT], "last_appeal_year": [2025], "last_appeal_result": ["No Change"],
        "ever_reduced_at_bor": [False]}))
    monkeypatch.setattr(condo.research, "fetch_assessor_page_facts", lambda pin: {
        "exemptions": {2025: {"Homeowner": "Yes", "Senior": "N/A"}, 2024: {"Homeowner": "N/A", "Senior": "N/A"}},
        "tax_code": "99001", "next_reassessment": 2027})
    monkeypatch.setattr(condo.research, "fetch_building_appeal_history", lambda pins: [
        {"body": "assessor", "tax_year": 2024, "case": "C1", "pins": 5, "assessed_before": 105000.0,
         "assessed_after": 100000.0, "pct_change": -0.0476, "result": "change", "represented": True}])
    photos = []
    monkeypatch.setattr(condo, "fetch_ground_photo",
                        lambda pin: photos.append(pin) or (jpeg_bytes(200, 150) if pin.endswith("0000") else None))
    monkeypatch.chdir(tmp_path)

    def run(no_enrich=False, no_photos=False, out_dir=None):
        args = argparse.Namespace(no_enrich=no_enrich, no_photos=no_photos, out_dir=out_dir,
                                  target_percentile=25)
        condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
        return tmp_path
    run.photos = photos
    return run


def test_run_condo_writes_every_output(condo_run, capsys):
    out = condo_run() / "output" / "2026"
    for suffix in ("my-property.csv", "building-units.csv", "building-sales.csv",
                   "neighborhood-sales.csv", "appeal-notes.txt", "appeal-form-answers.txt",
                   "comparable-pins.txt", "appeal-narrative.pdf"):
        assert (out / f"{SUBJECT}-{suffix}").exists(), suffix
    sales = pd.read_csv(out / f"{SUBJECT}-building-sales.csv", dtype=str)
    assert sales.at[0, "pins"] == f"{UNIT_B} {PARK_1}"
    assert "last Board of Review appeal was in 2025" in (out / f"{SUBJECT}-appeal-notes.txt").read_text()
    # Unit PIN has no photo, so it falls back to the building's base parcel.
    assert condo_run.photos == [SUBJECT, f"{PIN10}0000"]
    assert "1 nearby condo sale" not in capsys.readouterr().out


def test_run_condo_without_enrichment_or_photos(condo_run, tmp_path, capsys):
    condo_run(no_enrich=True, no_photos=True, out_dir=str(tmp_path / "custom"))
    out = tmp_path / "custom"
    assert not (out / f"{SUBJECT}-neighborhood-sales.csv").exists()
    assert (out / f"{SUBJECT}-appeal-narrative.pdf").exists()
    assert condo_run.photos == []
    assert "nearby condo sale" not in capsys.readouterr().out


def test_run_condo_with_no_building_sales(condo_run, monkeypatch, tmp_path):
    monkeypatch.setattr(condo, "fetch_building_sales", lambda building, year: pd.DataFrame())
    monkeypatch.setattr(condo, "fetch_neighborhood_sales",
                        lambda subject, pins, year, built: make_nbhd_sales({}).reindex(columns=["pins"]))
    monkeypatch.setattr(condo, "fetch_appeal_history", lambda pins: pd.DataFrame())
    monkeypatch.setattr(condo, "analyze", lambda *a: {
        "share": 0.3, "current_mv": 300000, "assessor_building_value": 1e6, "cases": [],
        "recommended": False, "sales_above_assessment": False, "n_units": 3, "weak_at_bor": False})
    out = condo_run(no_photos=True) / "output" / "2026"
    assert "No sales in the building" in (out / f"{SUBJECT}-comparable-pins.txt").read_text()


def test_run_condo_continues_when_lookups_fail(condo_run, monkeypatch, capsys):
    def fail(*args):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(condo, "fetch_neighborhood_sales", fail)
    monkeypatch.setattr(condo, "fetch_appeal_history", fail)
    condo_run(no_photos=True)
    err = capsys.readouterr().err
    assert "neighborhood sales lookup failed" in err
    assert "appeal history lookup failed" in err


def test_run_condo_passes_year_built_or_none(condo_run, monkeypatch):
    seen = []
    monkeypatch.setattr(condo, "fetch_neighborhood_sales",
                        lambda subject, pins, year, built: seen.append(built) or make_nbhd_sales({}))
    condo_run(no_photos=True)
    monkeypatch.setattr(condo, "fetch_condo_characteristics", lambda pin: {**CHARS, "char_yrblt": None})
    condo_run(no_photos=True)
    assert seen == [2010.0, None]


def test_comps_main_end_to_end_for_a_condo(condo_run, monkeypatch, tmp_path):
    """comps.main() routes a class 299 PIN through run_condo."""
    import comps
    monkeypatch.setattr(comps, "fetch_source_property",
                        lambda pin: {"attributes": subject_attrs(), "geometry": {}})
    monkeypatch.setattr(sys, "argv", ["comps.py", dash(SUBJECT), "--no-photos"])
    comps.main()
    assert (tmp_path / "output" / "2026" / f"{SUBJECT}-appeal-form-answers.txt").exists()


def test_fetch_sales_reads_parcel_count(http_get):
    http_get.queue(FakeResponse([
        {"pin": SUBJECT, "sale_date": "2025-01-01T00:00:00.000", "sale_price": "300000.0",
         "doc_no": "D1", "num_parcels_sale": "2.0"},
        {"pin": PARK_1, "sale_date": "2025-01-01T00:00:00.000", "sale_price": "300000.0",
         "doc_no": "D1", "num_parcels_sale": None},
    ]))
    assert condo._fetch_sales("x")["num_parcels_sale"].tolist() == [2.0, 1.0]


def test_run_condo_writes_filing_prompt_when_recommended(condo_run):
    out = condo_run(no_photos=True) / "output" / "2026"
    text = (out / f"{SUBJECT}-claude-filing-prompt.md").read_text()
    assert condo.CONDO_UNIFORMITY_EXPLANATION in text
    assert "(100 TEST ST 1A, CHICAGO, 60600)" in text       # unit already in the address
    assert f"{SUBJECT}-neighborhood-sales.csv" in text
    assert "condominium option" in text


def test_run_condo_skips_filing_prompt_when_not_recommended(condo_run, monkeypatch):
    monkeypatch.setattr(condo, "fetch_neighborhood_sales",
                        lambda subject, pins, year, built: make_nbhd_sales({2025: [0.92] * 5}))
    out = condo_run(no_photos=True) / "output" / "2026"
    assert not (out / f"{SUBJECT}-claude-filing-prompt.md").exists()


def test_condo_filing_prompt_without_unit_or_neighborhood_file(tmp_path):
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B], 240000.0)])
    a = condo.analyze(subject_attrs(), b, sales, None, 25)
    path = condo.write_condo_filing_prompt(tmp_path / "p.md", subject_attrs(UNITNO="9Z", city_state_zip=None),
                                           a, tmp_path, SUBJECT, False)
    text = path.read_text()
    assert "(100 TEST ST 1A unit 9Z)" in text
    assert '"Overvaluation"' in text
    assert "neighborhood-sales.csv" not in text


# --- Board of Review strength and related PINs --------------------------------

def big_building(n_units=6):
    """make_building plus extra units, so the building is over the BOR's 4-unit line."""
    b = make_building()
    extra = []
    for i in range(n_units - 3):
        pin = f"{PIN10}20{i:02d}"
        extra.append({**b.iloc[1].to_dict(), "pin": pin, "PIN14_dash": dash(pin), "UNITNO": f"9{i}",
                      "proration_rate": 0.0, "CURRENTVALUE_TOTAL": 0.0, "assessed_per_1pct": None})
    return pd.concat([b, pd.DataFrame(extra)], ignore_index=True)


def test_neighborhood_only_case_in_big_building_is_weak_at_bor():
    b = big_building(6)
    sales = make_building_sales(make_building(), [("2025-04-01", [UNIT_B], 330000.0)])
    a = condo.analyze(subject_attrs(), b, sales, make_nbhd_sales({2025: [0.80] * 5}), 25)
    assert a["n_units"] == 6 and a["weak_at_bor"] is True
    text = condo.build_condo_form_answers(subject_attrs(), CHARS, sales, a, 25)
    assert "RECOMMENDATION: possible, but WEAK" in text
    assert "this building has 6" in text


def test_neighborhood_case_in_small_building_is_not_weak():
    b = make_building()                                   # 3 units
    sales = make_building_sales(b, [("2025-04-01", [UNIT_B], 330000.0)])
    a = condo.analyze(subject_attrs(), b, sales, make_nbhd_sales({2025: [0.80] * 5}), 25)
    assert a["weak_at_bor"] is False
    assert "WEAK" not in condo.build_condo_form_answers(subject_attrs(), CHARS, sales, a, 25)


def test_overvaluation_case_is_not_weak_even_in_big_building():
    b = big_building(6)
    sales = make_building_sales(make_building(), [("2025-01-01", [UNIT_B], 240000.0)])
    a = condo.analyze(subject_attrs(), b, sales, None, 25)
    assert a["weak_at_bor"] is False


def test_related_pins_scale_with_the_subjects_reduction(capsys):
    b = make_building()
    a = {"recommended": True, "desired_mv": 270000.0, "current_mv": 300000.0}
    related = condo.related_pins(subject_attrs(), b, a, [
        dash(PARK_1), PARK_1,               # duplicate
        dash(SUBJECT),                      # the subject itself
        "99-99-999-999-9999",               # another building
        "123",                              # not a PIN
    ])
    assert len(related) == 1
    assert related[0]["label"] == "parking space P1"
    assert related[0]["desired_mv"] == pytest.approx(9000)        # 10,000 * 0.9
    err = capsys.readouterr().err
    assert "isn't in this condominium" in err and "does not look like a 14-digit PIN" in err


def test_related_pins_unchanged_when_not_recommended():
    b = make_building()
    b.loc[b["pin"] == UNIT_B, "UNITNO"] = None
    related = condo.related_pins(subject_attrs(), b, {"recommended": False}, [UNIT_B])
    assert related[0]["label"] == "unit"
    assert related[0]["desired_mv"] == related[0]["current_mv"]


def test_related_pins_in_narrative_form_answers_and_prompt(tmp_path):
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B], 240000.0)])
    a = condo.analyze(subject_attrs(), b, sales, None, 50)
    a["related"] = condo.related_pins(subject_attrs(), b, a, [PARK_1])
    narrative = condo.build_condo_narrative(subject_attrs(), CHARS, b, sales, None, a)
    assert f"* {dash(PARK_1)} (parking space P1, 1.00% share): Assessor's $10,000; requested $8,000." in narrative
    answers = condo.build_condo_form_answers(subject_attrs(), CHARS, sales, a, 50)
    assert f"{dash(PARK_1)} (parking space P1): Fair Market Value $10,000, Desired $8,000" in answers
    assert "--with-pin" not in answers
    prompt = condo.write_condo_filing_prompt(tmp_path / "p.md", subject_attrs(), a, tmp_path,
                                             SUBJECT, False).read_text()
    assert f"**{dash(PARK_1)}** (parking space P1): county value about $10,000, desired 8,000" in prompt
    assert "Combined: county value about $310,000, desired 248,000" in prompt
    assert '"Condo/Coop Assessment Appeal (2026)"' in prompt


def test_form_answers_without_related_suggest_with_pin():
    b = make_building()
    sales = make_building_sales(b, [("2025-01-01", [UNIT_B], 240000.0)])
    a = condo.analyze(subject_attrs(), b, sales, None, 50)
    text = condo.build_condo_form_answers(subject_attrs(), CHARS, sales, a, 50)
    assert "rerun with --with-pin" in text
    assert "Condo/Coop Assessment Appeal" in text


def test_run_condo_with_related_pin(condo_run, monkeypatch, tmp_path):
    monkeypatch.setattr(condo, "fetch_building_sales", lambda building, year: make_building_sales(
        make_building(), [("2025-01-01", [UNIT_B], 240000.0)]))
    args = argparse.Namespace(no_enrich=True, no_photos=True, out_dir=None, target_percentile=25,
                              with_pin=[dash(PARK_2)])
    condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
    prompt = (tmp_path / "output" / "2026" / f"{SUBJECT}-claude-filing-prompt.md").read_text()
    assert f"**{dash(PARK_2)}** (parking space P2)" in prompt


# --- research ----------------------------------------------------------------

def test_run_condo_writes_research_prompt_and_context(condo_run):
    import json
    out = condo_run(no_photos=True) / "output" / "2026"
    prompt = (out / f"{SUBJECT}-research-prompt.md").read_text()
    facts = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])
    assert facts["tool_analysis"]["recommended"] is True
    assert facts["tool_analysis"]["arguments_found"] == ["neighborhood_uniformity"]
    assert facts["property"]["units_in_building"] == 3
    assert facts["building_appeal_history"][0]["case"] == "C1"
    answers = (out / f"{SUBJECT}-appeal-form-answers.txt").read_text()
    assert "=== Your building's appeal history ===" in answers
    assert "Ask the association" in answers
    assert "  2025: Homeowner" in answers
    assert "Next scheduled reassessment: 2027." in answers


def test_context_lines_flags_a_missing_homeowner_exemption():
    lines = condo.context_lines({"exemptions": {2025: {"Homeowner": "N/A"}}}, [], 5)
    assert any("No homeowner exemption" in ln for ln in lines)
    assert condo.context_lines({}, [], 5) == []


def test_run_condo_applies_research(condo_run, tmp_path):
    from test_research import reply
    data = reply(pin=dash(SUBJECT))
    data["filing_windows"][0].update(opens="2000-01-01", closes="2999-01-01")
    data["researched_on"] = str(pd.Timestamp.now().date())
    # enrich on: the fixture's nearby sales give a neighborhood uniformity case
    args = argparse.Namespace(no_enrich=False, no_photos=True, out_dir=None, target_percentile=25,
                              with_pin=[dash(PARK_1)], research_data=data, accept_research_value=False)
    condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
    out = tmp_path / "output" / "2026"
    prompt = (out / f"{SUBJECT}-claude-filing-prompt.md").read_text()
    assert '"Condo/Coop Assessment Appeal (2027)"' in prompt
    assert (out / f"{SUBJECT}-research-review.txt").read_text().startswith("=== Research review")


def test_run_condo_research_blocks_and_keeps_value_when_not_recommended(condo_run, monkeypatch, tmp_path):
    from test_research import reply
    monkeypatch.setattr(condo, "fetch_neighborhood_sales",
                        lambda subject, pins, year, built: make_nbhd_sales({2025: [0.92] * 5}))
    data = reply(pin=dash(SUBJECT))
    args = argparse.Namespace(no_enrich=False, no_photos=True, out_dir=None, target_percentile=25,
                              with_pin=[], research_data=data, accept_research_value=False)
    condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
    out = tmp_path / "output" / "2026"
    assert not (out / f"{SUBJECT}-claude-filing-prompt.md").exists()
    assert "research can't change that" in (out / f"{SUBJECT}-research-review.txt").read_text()


def test_run_condo_continues_when_building_history_fails(condo_run, monkeypatch, capsys):
    def fail(pins):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(condo.research, "fetch_building_appeal_history", fail)
    condo_run(no_photos=True)
    assert "building appeal history lookup failed" in capsys.readouterr().err


def test_run_condo_removes_stale_prompts_for_itself_and_related_pins(condo_run, monkeypatch, tmp_path):
    out = tmp_path / "output" / "2026"
    out.mkdir(parents=True)
    for pin in (SUBJECT, PARK_1):
        (out / f"{pin}-claude-filing-prompt.md").write_text("from an earlier run")
    monkeypatch.setattr(condo, "fetch_neighborhood_sales",
                        lambda subject, pins, year, built: make_nbhd_sales({2025: [0.92] * 5}))
    args = argparse.Namespace(no_enrich=False, no_photos=True, out_dir=None, target_percentile=25,
                              with_pin=[PARK_1])
    condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
    assert not (out / f"{SUBJECT}-claude-filing-prompt.md").exists()
    assert not (out / f"{PARK_1}-claude-filing-prompt.md").exists()


def test_run_condo_with_related_pin_replaces_its_separate_prompt(condo_run, tmp_path):
    out = tmp_path / "output" / "2026"
    out.mkdir(parents=True)
    (out / f"{PARK_1}-claude-filing-prompt.md").write_text("separate filing")
    args = argparse.Namespace(no_enrich=False, no_photos=True, out_dir=None, target_percentile=25,
                              with_pin=[PARK_1])
    condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
    assert (out / f"{SUBJECT}-claude-filing-prompt.md").exists()      # the combined appeal
    assert not (out / f"{PARK_1}-claude-filing-prompt.md").exists()


def test_run_condo_research_savings_include_related_pins(condo_run, tmp_path):
    from test_research import reply
    data = reply(pin=dash(SUBJECT))
    data["filing_windows"][0].update(opens="2000-01-01", closes="2999-01-01")
    data["researched_on"] = str(pd.Timestamp.now().date())
    args = argparse.Namespace(no_enrich=False, no_photos=True, out_dir=None, target_percentile=25,
                              with_pin=[PARK_1], research_data=data, accept_research_value=False)
    condo.run_condo({"attributes": subject_attrs(), "geometry": {}}, args)
    review = (tmp_path / "output" / "2026" / f"{SUBJECT}-research-review.txt").read_text()
    assert "Estimated tax saving for this PIN if granted" in review
    assert "With the other PIN(s) on this appeal: about $" in review
