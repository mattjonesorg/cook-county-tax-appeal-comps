import argparse
import sys

import pandas as pd
import pytest
import requests

import comps
from conftest import FakeResponse, jpeg_bytes

SUBJECT_PIN = "99-01-001-001-0000"
SUBJECT_PIN14 = "99010010010000"


def house_attrs(**overrides):
    attrs = {
        "PIN14": SUBJECT_PIN14, "PIN14_dash": SUBJECT_PIN, "street_address": "1 TEST ST",
        "city_state_zip": "CHICAGO, 60600", "township_name": "Testville",
        "tax_municipality_name": "CITY OF TEST", "NBHD": 10, "BCLASS": "203",
        "major_class_description": "Residential", "LANDSF": 3000.0, "BLDGSQFT": 1500.0,
        "BLDGAGE": 50, "bldg_const_desc": "Frame", "CURRENTVALUE_TOTAL": 40000,
        "CURRENTVALUE_LAND": 10000, "CURRENTVALUE_BLDG": 30000,
        "current_value_desc": "2026 Assessor Certified",
    }
    attrs.update(overrides)
    return attrs


def comp_attrs(n, bldg_value, land_value=9000, bldg_sqft=1500.0, land_sf=3000.0, age=50, total=None):
    return {
        "PIN14": f"9901001002{n:04d}", "PIN14_dash": f"99-01-001-002-{n:04d}",
        "street_address": f"{n} COMP AVE", "city_state_zip": "CHICAGO, 60600",
        "LANDSF": land_sf, "BLDGSQFT": bldg_sqft, "BLDGAGE": age, "bldg_const_desc": "Frame",
        "BCLASS": "203", "CURRENTVALUE_TOTAL": total if total is not None else bldg_value + land_value,
        "CURRENTVALUE_LAND": land_value, "CURRENTVALUE_BLDG": bldg_value,
    }


def comps_frame(rows):
    return comps.add_per_sqft_columns(pd.DataFrame(rows))


# --- small helpers -----------------------------------------------------------

def test_assessment_year_reads_leading_year():
    assert comps.assessment_year("2026 Assessor Certified") == "2026"


def test_assessment_year_falls_back_to_this_year():
    assert comps.assessment_year(None) == str(pd.Timestamp.now().year)


@pytest.mark.parametrize("raw", ["99-01-001-001-0000", "99010010010000", "99 01 001 001 0000"])
def test_normalize_pin_accepts_any_punctuation(raw):
    assert comps.normalize_pin(raw) == SUBJECT_PIN


def test_normalize_pin_rejects_wrong_length():
    with pytest.raises(ValueError):
        comps.normalize_pin("99-01-001-001")


def test_soql_pin_list():
    assert comps.soql_pin_list(["a", "b"]) == "('a','b')"


# --- fetch_source_property ---------------------------------------------------

def test_fetch_source_property_returns_attributes_and_geometry(http_get):
    http_get.queue(FakeResponse({"features": [{"attributes": {"PIN14": "x"}, "geometry": {"rings": []}}]}))
    result = comps.fetch_source_property(SUBJECT_PIN)
    assert result == {"attributes": {"PIN14": "x"}, "geometry": {"rings": []}}
    assert http_get.calls[0][1]["params"]["where"] == f"PIN14_dash='{SUBJECT_PIN}'"


def test_fetch_source_property_raises_on_api_error(http_get):
    http_get.queue(FakeResponse({"error": "bad"}))
    with pytest.raises(RuntimeError, match="bad"):
        comps.fetch_source_property(SUBJECT_PIN)


def test_fetch_source_property_raises_when_pin_unknown(http_get):
    http_get.queue(FakeResponse({"features": []}))
    with pytest.raises(ValueError, match="No property found"):
        comps.fetch_source_property(SUBJECT_PIN)


def test_fetch_source_property_raises_on_http_error(http_get):
    http_get.queue(FakeResponse(status_code=500))
    with pytest.raises(requests.HTTPError):
        comps.fetch_source_property(SUBJECT_PIN)


# --- fetch_comparables -------------------------------------------------------

def test_fetch_comparables_applies_cookviewer_tolerances(http_get):
    http_get.queue(FakeResponse({"features": [{"attributes": {"PIN14": "c1"}}]}))
    source = {"attributes": house_attrs(), "geometry": {"rings": [[[0, 0]]]}}
    assert comps.fetch_comparables(source) == [{"PIN14": "c1"}]
    params = http_get.calls[0][1]["params"]
    where = params["where"]
    assert "BLDGSQFT >= 1350.0 AND BLDGSQFT <= 1650.0" in where
    assert "LANDSF >= 2700 AND LANDSF <= 3300" in where
    assert "BLDGAGE >= 35 AND BLDGAGE <= 65" in where
    assert f"PIN14 <> '{SUBJECT_PIN14}'" in where
    assert params["distance"] == comps.SEARCH_RADIUS_MILES


def test_fetch_comparables_raises_on_api_error(http_get):
    http_get.queue(FakeResponse({"error": "nope"}))
    with pytest.raises(RuntimeError):
        comps.fetch_comparables({"attributes": house_attrs(), "geometry": {}})


# --- fetch_recent_sales ------------------------------------------------------

def test_fetch_recent_sales_with_no_pins_skips_the_request():
    df = comps.fetch_recent_sales([])
    assert df.empty and list(df.columns) == ["PIN14", "last_sale_date", "last_sale_price"]


def test_fetch_recent_sales_with_no_rows(http_get):
    http_get.queue(FakeResponse([]))
    assert comps.fetch_recent_sales(["p1"]).empty


def test_fetch_recent_sales_keeps_latest_sale_per_pin(http_get):
    http_get.queue(FakeResponse([
        {"pin": "p1", "sale_date": "2024-01-01T00:00:00.000", "sale_price": "100000"},
        {"pin": "p1", "sale_date": "2025-06-01T00:00:00.000", "sale_price": "150000"},
        {"pin": "p2", "sale_date": "2023-03-01T00:00:00.000", "sale_price": "90000"},
    ]))
    df = comps.fetch_recent_sales(["p1", "p2"]).set_index("PIN14")
    assert df.at["p1", "last_sale_price"] == 150000
    assert df.at["p1", "last_sale_date"] == pd.Timestamp("2025-06-01")
    assert df.at["p2", "last_sale_price"] == 90000


# --- fetch_appeal_history ----------------------------------------------------

def test_fetch_appeal_history_with_no_pins():
    assert comps.fetch_appeal_history([]).empty


def test_fetch_appeal_history_with_no_rows(http_get):
    http_get.queue(FakeResponse([]))
    assert comps.fetch_appeal_history(["p1"]).empty


def test_fetch_appeal_history_summarizes_latest_and_any_reduction(http_get):
    http_get.queue(FakeResponse([
        {"pin": "p1", "tax_year": "2025", "result": "No Change",
         "assessor_totalvalue": "100", "bor_totalvalue": "100"},
        {"pin": "p1", "tax_year": "2023", "result": "Decrease",
         "assessor_totalvalue": "100", "bor_totalvalue": "90"},
        {"pin": "p2", "tax_year": "2024", "result": "No Change",
         "assessor_totalvalue": "50", "bor_totalvalue": "50"},
    ]))
    df = comps.fetch_appeal_history(["p1", "p2"]).set_index("PIN14")
    assert df.at["p1", "last_appeal_year"] == 2025
    assert df.at["p1", "last_appeal_result"] == "No Change"
    assert bool(df.at["p1", "ever_reduced_at_bor"]) is True
    assert bool(df.at["p2", "ever_reduced_at_bor"]) is False


# --- per-sqft and scoring ----------------------------------------------------

def test_add_per_sqft_columns():
    df = comps_frame([comp_attrs(1, bldg_value=15000)])
    assert df.at[0, "building_value_per_square_foot"] == 10.0
    assert df.at[0, "land_value_per_square_foot"] == 3.0
    assert df.at[0, "url"].endswith("/pin/99010010020001")


def test_add_evidence_score_weights_appeal_reduction_and_low_sale():
    df = comps_frame([comp_attrs(1, 15000), comp_attrs(2, 15000), comp_attrs(3, 15000)])
    df["ever_reduced_at_bor"] = [True, None, False]
    df["last_sale_price"] = [None, 200000.0, 300000.0]  # comp 2: assessed 24000 > 20000 implied
    scored = comps.add_evidence_score(df)
    assert scored["evidence_score"].tolist() == [2, 1, 0]


# --- text building -----------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (100, "100 sqft (same as mine)"),
    (120, "120 sqft (20 sqft bigger)"),
    (80, "80 sqft (20 sqft smaller)"),
])
def test_compare(value, expected):
    assert comps._compare(value, 100, "sqft", "bigger", "smaller") == expected


def test_similarity_phrase_mentions_every_dimension():
    mine = pd.Series(house_attrs())
    comp = pd.Series(comp_attrs(1, 15000, bldg_sqft=1400.0, age=55))
    phrase = comps.similarity_phrase(comp, mine)
    assert "100 sqft building smaller" in phrase
    assert "same as mine" in phrase
    assert "5 yrs older" in phrase
    assert "same class (203) and frame construction" in phrase


def test_format_comp_line_with_evidence_tags():
    mine = comps_frame([house_attrs()]).iloc[0]
    row = comps_frame([comp_attrs(1, 15000)]).iloc[0].copy()
    row["ever_reduced_at_bor"] = True
    row["last_appeal_year"] = 2024.0
    row["last_sale_price"] = 200000.0
    row["last_sale_date"] = pd.Timestamp("2025-02-01")
    line = comps.format_comp_line(row, mine)
    assert "reduced on appeal in 2024" in line
    assert "sold Feb 2025 for $200,000" in line
    assert "$10.00/sqft building value (mine: $20.00/sqft)" in line


def test_format_comp_line_sale_with_unknown_date():
    mine = comps_frame([house_attrs()]).iloc[0]
    row = comps_frame([comp_attrs(1, 15000)]).iloc[0].copy()
    row["last_sale_price"] = 100000.0
    row["last_sale_date"] = pd.NaT
    assert "sold recently" in comps.format_comp_line(row, mine)


def test_format_comp_line_without_evidence_has_no_tags():
    mine = comps_frame([house_attrs()]).iloc[0]
    row = comps_frame([comp_attrs(1, 15000)]).iloc[0]
    assert "[" not in comps.format_comp_line(row, mine)


def test_build_narrative_includes_prior_appeal_and_each_comp():
    mine = comps_frame([house_attrs()]).iloc[0].copy()
    mine["last_appeal_year"] = 2024.0
    mine["last_appeal_result"] = "No Change"
    cheaper = comps_frame([comp_attrs(1, 15000), comp_attrs(2, 16000)])
    text = comps.build_narrative(mine, cheaper)
    assert "last Board of Review appeal was in 2024, result: No Change" in text
    assert "99-01-001-002-0001" in text and "99-01-001-002-0002" in text


def test_build_narrative_without_prior_appeal():
    mine = comps_frame([house_attrs()]).iloc[0]
    text = comps.build_narrative(mine, comps_frame([comp_attrs(1, 15000)]))
    assert "For reference" not in text


# --- photos and PDF ----------------------------------------------------------

def test_fetch_ground_photo_returns_none_on_network_error(http_get):
    http_get.queue(requests.ConnectionError("down"))
    assert comps.fetch_ground_photo("p") is None


@pytest.mark.parametrize("response", [
    FakeResponse(status_code=404),
    FakeResponse(content=b"x" * 5000, headers={"Content-Type": "text/html"}),
    FakeResponse(content=b"tiny", headers={"Content-Type": "image/jpeg"}),
])
def test_fetch_ground_photo_rejects_non_photos(http_get, response):
    http_get.queue(response)
    assert comps.fetch_ground_photo("p") is None


def test_fetch_ground_photo_downscales_real_photo(http_get):
    from PIL import Image
    import io
    http_get.queue(FakeResponse(content=jpeg_bytes(2500, 1800), headers={"Content-Type": "image/jpeg"}))
    photo = comps.fetch_ground_photo("p")
    assert Image.open(io.BytesIO(photo)).width == 1000


def test_compress_photo_returns_input_when_not_an_image():
    assert comps._compress_photo(b"not an image") == b"not an image"


def test_build_narrative_pdf_with_and_without_photos(tmp_path):
    path = tmp_path / "n.pdf"
    comps.build_narrative_pdf(path, SUBJECT_PIN, "Para <one> & two\n\nPara\tthree",
                              [("with photo", jpeg_bytes(400, 300)), ("no photo", None)])
    assert path.read_bytes().startswith(b"%PDF")


def test_build_narrative_pdf_text_only(tmp_path):
    path = tmp_path / "n.pdf"
    comps.build_narrative_pdf(path, SUBJECT_PIN, "Just text", [])
    assert path.exists()


# --- target values and form answers ------------------------------------------

def test_cite_comps():
    df = comps_frame([comp_attrs(1, 15000)])
    assert comps.cite_comps(df, "building_value_per_square_foot") == \
        "99-01-001-002-0001 (1 COMP AVE, $10.00/sqft)"


def test_suggest_target_values_uses_percentile_of_comps():
    mine = comps_frame([house_attrs()]).iloc[0]
    bldg = comps_frame([comp_attrs(1, 15000), comp_attrs(2, 22500)])  # $10 and $15/sqft
    land = comps_frame([comp_attrs(3, 15000, land_value=6000)])        # $2/sqft land
    values = comps.suggest_target_values(mine, bldg, land, percentile=50)
    assert values["target_building_value"] == pytest.approx(12.5 * 1500)
    assert values["target_land_value"] == pytest.approx(2 * 3000)
    assert values["desired_market_value"] == pytest.approx((18750 + 6000) / 0.10)
    assert values["current_market_value"] == pytest.approx(400000)


def test_suggest_target_values_keeps_current_values_without_comps():
    mine = comps_frame([house_attrs()]).iloc[0]
    empty = comps_frame([comp_attrs(1, 15000)]).iloc[0:0]
    values = comps.suggest_target_values(mine, empty, empty)
    assert values["target_assessed_total"] == 40000


def test_has_sale_evidence():
    df = comps_frame([comp_attrs(1, 15000)])
    assert comps.has_sale_evidence(df) is False                 # no sale column
    assert comps.has_sale_evidence(df.iloc[0:0]) is False       # empty
    df["last_sale_price"] = [100000.0]                          # 24000 assessed > 10000 implied
    assert comps.has_sale_evidence(df) is True
    df["last_sale_price"] = [1000000.0]
    assert comps.has_sale_evidence(df) is False


def test_build_form_answers_without_comps_says_not_to_file():
    mine = comps_frame([house_attrs()]).iloc[0]
    empty = comps_frame([comp_attrs(1, 15000)]).iloc[0:0]
    assert "skip this appeal cycle" in comps.build_form_answers(mine, empty, empty)


def test_build_form_answers_with_sale_evidence_checks_both_reasons():
    mine = comps_frame([house_attrs()]).iloc[0]
    bldg = comps_frame([comp_attrs(1, 15000)])
    bldg["last_sale_price"] = [100000.0]
    bldg["ever_reduced_at_bor"] = [True]
    text = comps.build_form_answers(mine, bldg, bldg.iloc[0:0])
    assert '"Lack of Uniformity/Comparables" and "Overvaluation"' in text
    assert comps.OVERVALUATION_EXPLANATION in text
    assert "25th percentile" in text
    assert "-- reduced on appeal" in text


def test_build_form_answers_median_label_and_land_only_comps():
    mine = comps_frame([house_attrs()]).iloc[0]
    land = comps_frame([comp_attrs(1, 15000, land_value=6000)])
    text = comps.build_form_answers(mine, land.iloc[0:0], land, percentile=50)
    assert "median $/sqft" in text
    assert '"Overvaluation"' not in text
    assert "$2.00/sqft" in text
    assert "No comps to suggest" in text


def test_build_comparable_pins_list_caps_at_six():
    bldg = comps_frame([comp_attrs(n, 15000) for n in range(1, 9)])
    lines = comps.build_comparable_pins_list(SUBJECT_PIN, bldg).splitlines()
    assert lines[-1].startswith("6. ")
    assert len([ln for ln in lines if ln[:1].isdigit()]) == 6


def test_build_comparable_pins_list_empty():
    empty = comps_frame([comp_attrs(1, 15000)]).iloc[0:0]
    assert "No qualifying comparables" in comps.build_comparable_pins_list(SUBJECT_PIN, empty)


# --- main --------------------------------------------------------------------

@pytest.fixture
def house_main(monkeypatch, tmp_path):
    """Run comps.main() with every fetch mocked."""
    source = {"attributes": house_attrs(), "geometry": {"rings": []}}
    monkeypatch.setattr(comps, "fetch_source_property", lambda pin: source)
    monkeypatch.setattr(comps, "fetch_comparables", lambda src: [
        comp_attrs(1, 15000), comp_attrs(2, 45000, land_value=6000), comp_attrs(3, 20000),
    ])
    monkeypatch.setattr(comps, "fetch_recent_sales", lambda pins: pd.DataFrame({
        "PIN14": ["99010010020001"], "last_sale_date": [pd.Timestamp("2025-01-01")],
        "last_sale_price": [100000.0]}))
    monkeypatch.setattr(comps, "fetch_appeal_history", lambda pins: pd.DataFrame({
        "PIN14": ["99010010020003", SUBJECT_PIN14], "last_appeal_year": [2024, 2025],
        "last_appeal_result": ["Decrease", "No Change"], "ever_reduced_at_bor": [True, False]}))
    monkeypatch.setattr(comps, "fetch_ground_photo", lambda pin: jpeg_bytes(200, 150))
    import research
    monkeypatch.setattr(research, "fetch_assessor_page_facts", lambda pin: {
        "exemptions": {2025: {"Homeowner": "Yes"}}, "tax_code": "99001", "next_reassessment": 2027})
    monkeypatch.chdir(tmp_path)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["comps.py", SUBJECT_PIN, *argv])
        comps.main()
        return tmp_path
    return run


def test_main_writes_every_output_file(house_main, capsys):
    out = house_main() / "output" / "2026"
    for suffix in ("my-property.csv", "comparables-all.csv", "comparables-building.csv",
                   "comparables-land.csv", "appeal-notes.txt", "appeal-form-answers.txt",
                   "comparable-pins.txt", "appeal-narrative.pdf"):
        assert (out / f"{SUBJECT_PIN14}-{suffix}").exists(), suffix
    building = pd.read_csv(out / f"{SUBJECT_PIN14}-comparables-building.csv", dtype={"PIN14": str})
    # comp 2 ($30/sqft) is dearer than the subject's $20/sqft and drops out;
    # comp 3 was reduced on appeal (score 2), so it outranks comp 1 (a low sale, score 1).
    assert building["PIN14"].tolist() == ["99010010020003", "99010010020001"]
    assert "found 3/3 photos" in capsys.readouterr().out


def test_main_with_out_dir_and_no_enrich_or_photos(house_main, tmp_path, capsys):
    house_main("--out-dir", "custom", "--no-enrich", "--no-photos")
    assert (tmp_path / "custom" / f"{SUBJECT_PIN14}-appeal-narrative.pdf").exists()
    assert "Checking recent sales" not in capsys.readouterr().out


def test_main_continues_when_enrichment_lookups_fail(house_main, monkeypatch, capsys):
    def fail(pins):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(comps, "fetch_recent_sales", fail)
    monkeypatch.setattr(comps, "fetch_appeal_history", fail)
    house_main("--no-photos")
    err = capsys.readouterr().err
    assert "sales lookup failed" in err and "appeal history lookup failed" in err


def test_main_exits_when_no_comparables(house_main, monkeypatch):
    monkeypatch.setattr(comps, "fetch_comparables", lambda src: [])
    with pytest.raises(SystemExit) as exc:
        house_main()
    assert exc.value.code == 1


def test_main_rejects_out_of_range_percentile(house_main):
    with pytest.raises(SystemExit) as exc:
        house_main("--target-percentile", "150")
    assert exc.value.code == 2


def test_main_hands_condo_pins_to_condo_module(monkeypatch):
    import condo
    source = {"attributes": house_attrs(BCLASS="299"), "geometry": {}}
    monkeypatch.setattr(comps, "fetch_source_property", lambda pin: source)
    seen = {}
    monkeypatch.setattr(condo, "run_condo", lambda src, args: seen.update(src=src, args=args))
    monkeypatch.setattr(sys, "argv", ["comps.py", SUBJECT_PIN])
    comps.main()
    assert seen["src"] is source
    assert isinstance(seen["args"], argparse.Namespace)


def test_reduced_on_appeal_tag_survives_numpy_booleans():
    """When every comp has an appeal record, the merged column is numpy bool,
    not Python bool -- the tag must still show."""
    mine = comps_frame([house_attrs()]).iloc[0]
    df = comps_frame([comp_attrs(1, 15000)]).merge(
        pd.DataFrame({"PIN14": ["99010010020001"], "last_appeal_year": [2024],
                      "ever_reduced_at_bor": [True]}), on="PIN14", how="left")
    assert df["ever_reduced_at_bor"].dtype == bool
    assert "reduced on appeal in 2024" in comps.format_comp_line(df.iloc[0], mine)
    assert "-- reduced on appeal" in comps.build_comparables_tab_guidance(df)


def test_main_writes_filing_prompt_with_comps_to_select(house_main):
    out = house_main("--no-photos") / "output" / "2026"
    text = (out / f"{SUBJECT_PIN14}-claude-filing-prompt.md").read_text()
    assert "   1. 99-01-001-002-0003\n   2. 99-01-001-002-0001" in text
    assert '"Overvaluation"' in text           # comp 1 sold below its assessment
    assert "Comparable Property PIN(s)" in text


def test_main_skips_filing_prompt_without_cheaper_comps(house_main, monkeypatch):
    monkeypatch.setattr(comps, "fetch_comparables", lambda src: [comp_attrs(1, 60000, land_value=20000)])
    out = house_main("--no-photos", "--no-enrich") / "output" / "2026"
    assert not (out / f"{SUBJECT_PIN14}-claude-filing-prompt.md").exists()


def test_main_warns_that_with_pin_is_condo_only(house_main, capsys):
    house_main("--no-photos", "--no-enrich", "--with-pin", "99-01-001-001-0001")
    assert "--with-pin is only used for condominium PINs" in capsys.readouterr().err


# --- research round trip -----------------------------------------------------

def house_reply(**rec):
    from test_research import reply
    data = reply(pin=SUBJECT_PIN)
    data["filing_windows"][0]["filing_type_name"] = "Residential Assessment Appeal"
    data["accepted_arguments"] = []
    data["researched_on"] = str(pd.Timestamp.now().date())
    data["filing_windows"][0].update(opens="2000-01-01", closes="2999-01-01")
    data["recommendation"].update(rec)
    return data


def test_main_writes_research_prompt(house_main):
    out = house_main("--no-photos") / "output" / "2026"
    text = (out / f"{SUBJECT_PIN14}-research-prompt.md").read_text()
    assert '"kind": "house (class 2 residential)"' in text
    assert '"comparable_uniformity"' in text
    assert '"tax_code": "99001"' in text


def test_main_applies_research_to_the_filing_prompt(house_main, tmp_path):
    import json
    (tmp_path / "r.json").write_text(json.dumps(house_reply(suggested_desired_market_value=399000)))
    out = house_main("--no-photos", "--research", str(tmp_path / "r.json")) / "output" / "2026"
    prompt = (out / f"{SUBJECT_PIN14}-claude-filing-prompt.md").read_text()
    assert "CCAO_APPEAL_RES_2027" in prompt
    assert "Desired Market Value: **399,000**" in prompt
    answers = (out / f"{SUBJECT_PIN14}-appeal-form-answers.txt").read_text()
    assert answers.startswith("=== Research review ===")
    assert (out / f"{SUBJECT_PIN14}-research-review.txt").exists()


def test_main_research_can_block_the_filing_prompt(house_main, tmp_path):
    import json
    (tmp_path / "r.json").write_text(json.dumps(house_reply(verdict="do_not_file")))
    out = house_main("--no-photos", "--research", str(tmp_path / "r.json")) / "output" / "2026"
    assert not (out / f"{SUBJECT_PIN14}-claude-filing-prompt.md").exists()
    assert "NOT written" in (out / f"{SUBJECT_PIN14}-research-review.txt").read_text()


def test_main_rejects_bad_research_before_any_lookup(house_main, monkeypatch, tmp_path, capsys):
    (tmp_path / "r.json").write_text('{"schema_version": 1}')
    monkeypatch.setattr(comps, "fetch_source_property",
                        lambda pin: pytest.fail("looked up the property before checking research"))
    with pytest.raises(SystemExit) as exc:
        house_main("--research", str(tmp_path / "r.json"))
    assert exc.value.code == 2
    assert "can't be used" in capsys.readouterr().err


def test_main_reports_a_missing_research_file(house_main, tmp_path, capsys):
    with pytest.raises(SystemExit):
        house_main("--research", str(tmp_path / "missing.json"))
    assert "missing.json" in capsys.readouterr().err


def test_main_removes_a_stale_filing_prompt_when_research_blocks(house_main, tmp_path):
    import json
    out = tmp_path / "output" / "2026"
    out.mkdir(parents=True)
    (out / f"{SUBJECT_PIN14}-claude-filing-prompt.md").write_text("from an earlier run")
    (tmp_path / "r.json").write_text(json.dumps(house_reply(verdict="wait")))
    house_main("--no-photos", "--research", str(tmp_path / "r.json"))
    assert not (out / f"{SUBJECT_PIN14}-claude-filing-prompt.md").exists()
