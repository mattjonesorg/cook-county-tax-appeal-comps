"""Unit tests for research.py: the research prompt, reading and checking a
pasted reply, and applying it. All data is made up."""
import copy
import json
from datetime import date

import pytest
import requests

import research
from conftest import FakeResponse

PIN = "99-02-002-002-1001"
TODAY = date(2027, 6, 15)


def reply(**overrides):
    """A complete, valid research reply. Overrides replace top-level keys."""
    data = {
        "schema_version": 1,
        "pin": PIN,
        "researched_on": "2027-06-14",
        "filing_windows": [
            {"body": "assessor", "tax_year": 2027, "township": "Testville", "status": "open",
             "opens": "2027-06-01", "closes": "2027-07-15",
             "filing_type_name": "Condo/Coop Assessment Appeal", "url": "https://example.gov/file",
             "sources": ["https://example.gov/calendar"]},
            {"body": "board_of_review", "tax_year": 2027, "township": "Testville",
             "status": "not_yet_open", "opens": "2027-09-01", "closes": None,
             "filing_type_name": None, "url": "https://example.gov/bor",
             "sources": ["https://example.gov/bor-dates"]},
        ],
        "accepted_arguments": [
            {"body": "assessor", "argument": "neighborhood_uniformity", "accepted": "yes",
             "conditions": "", "sources": ["https://example.gov/rules"]},
            {"body": "board_of_review", "argument": "neighborhood_uniformity", "accepted": "no",
             "conditions": "only buildings of 4 units or fewer",
             "sources": ["https://example.gov/checklist"]},
        ],
        "required_documents": [{"body": "board_of_review", "document": "Condo sales analysis",
                                "sources": ["https://example.gov/forms"]}],
        "tax_estimate": {"tax_year": 2025, "tax_rate_percent": 7.0, "equalization_factor": 3.0,
                         "sources": ["https://example.gov/rates"]},
        "market_context": {"direction": "rising", "summary": "Prices up.",
                           "sources": ["https://example.com/market"]},
        "recommendation": {"verdict": "file", "reasons": ["Assessed above neighbors."],
                           "suggested_desired_market_value": None,
                           "sources": ["https://example.gov/rules"]},
        "caveats": [],
    }
    data.update(overrides)
    return data


def apply(data=None, **kwargs):
    params = dict(arguments=["neighborhood_uniformity"], recommended=True,
                  current_mv=300000.0, desired_mv=270000.0, today=TODAY)
    params.update(kwargs)
    return research.apply_research(data or reply(), **params)


# --- Assessor PIN page -------------------------------------------------------

PAGE = """<html><script>var x = "Taxcode 1";</script><div>Taxcode 99001</div>
<p>Next Scheduled Reassessment 2027</p>
<h2>Exemption History &amp; Status</h2>
<table><tr><th>Homeowner</th><th>Senior</th><th>Senior Freeze</th><th>Disabled Persons</th></tr>
<tr><td>2025</td><td>Yes</td><td>N/A</td><td>N/A</td><td>N/A</td></tr>
<tr><td>2024</td><td>N/A</td><td>N/A</td><td>N/A</td><td>N/A</td></tr></table>
<h2>Appeal History</h2>""".replace("&amp;", "&")


def test_parse_assessor_page():
    facts = research.parse_assessor_page(PAGE)
    assert facts["tax_code"] == "99001"            # not the one inside <script>
    assert facts["next_reassessment"] == 2027
    assert facts["exemptions"][2025] == {"Homeowner": "Yes", "Senior": "N/A",
                                         "Senior Freeze": "N/A", "Disabled Persons": "N/A"}
    assert facts["exemptions"][2024]["Homeowner"] == "N/A"


def test_parse_assessor_page_without_the_sections():
    assert research.parse_assessor_page("<p>nothing here</p>") == {}


def test_parse_exemption_table_edge_cases():
    assert research.parse_exemption_table("Homeowner Senior no years") == {}
    # a row whose cell count doesn't match the headers is skipped
    assert research.parse_exemption_table("Homeowner Senior 2025 Yes") == {}


def test_fetch_assessor_page_facts(http_get):
    http_get.queue(FakeResponse(), FakeResponse(status_code=404), requests.ConnectionError("x"))
    http_get.responses[0].text = PAGE
    assert research.fetch_assessor_page_facts("p")["tax_code"] == "99001"
    assert research.fetch_assessor_page_facts("p") == {}
    assert research.fetch_assessor_page_facts("p") == {}


# --- building appeal history -------------------------------------------------

def test_fetch_building_appeal_history_groups_by_body_year_case(http_get):
    http_get.queue(
        FakeResponse([
            {"pin": "a", "year": "2024", "case_no": "C1", "change": "change",
             "mailed_tot": "100", "certified_tot": "90", "agent_code": "77"},
            {"pin": "b", "year": "2024", "case_no": "C1", "change": "change",
             "mailed_tot": "100", "certified_tot": "90", "agent_code": "77"},
        ]),
        FakeResponse([
            {"pin": "a", "tax_year": "2024", "result": "No Change", "assessor_totalvalue": "90",
             "bor_totalvalue": "90", "attorneycode": "0"},
            {"pin": "a", "tax_year": "2023", "result": "Decrease", "assessor_totalvalue": "100",
             "bor_totalvalue": "80", "attorneycode": "123"},
        ]),
    )
    history = research.fetch_building_appeal_history(["a", "b"])
    assessor_params = http_get.calls[0][1]["params"]
    assert "appellant" not in assessor_params["$select"]
    assert "appellant" not in http_get.calls[1][1]["params"]["$select"]
    assert [(h["body"], h["tax_year"]) for h in history] == [
        ("board_of_review", 2023), ("assessor", 2024), ("board_of_review", 2024)]
    assessor = history[1]
    assert assessor["pins"] == 2 and assessor["pct_change"] == -0.1 and assessor["represented"]
    assert history[0]["represented"] is True and history[2]["represented"] is False


def test_fetch_building_appeal_history_empty(http_get):
    assert research.fetch_building_appeal_history([]) == []
    http_get.queue(FakeResponse([]), FakeResponse([]))
    assert research.fetch_building_appeal_history(["a"]) == []


def test_history_and_exemption_lines():
    lines = research.history_lines([
        {"body": "assessor", "tax_year": 2024, "case": "C1", "pins": 30, "assessed_before": 100.0,
         "assessed_after": 96.0, "pct_change": -0.04, "result": "change", "represented": True},
        {"body": "board_of_review", "tax_year": 2024, "case": "", "pins": 1, "assessed_before": 0.0,
         "assessed_after": 0.0, "pct_change": None, "result": "", "represented": False},
    ], building_pins=30)
    assert lines[0] == ("  2024 Assessor: all 30 PINs, by an attorney/tax representative; change "
                        "($100 -> $96 assessed, -4.00%)")
    assert lines[1] == "  2024 Board of Review: 1 PIN(s); decided ($0 -> $0 assessed, no change)"
    assert research.exemption_lines({2024: {"Homeowner": "N/A"}, 2025: {"Homeowner": "Yes"}}) == [
        "  2025: Homeowner", "  2024: none"]


# --- the prompt --------------------------------------------------------------

def test_research_prompt_is_model_neutral_and_carries_facts(tmp_path):
    path = research.write_research_prompt(tmp_path / "r.md", {"pin": PIN, "today": "2027-06-14"})
    text = path.read_text()
    assert '"pin": "99-02-002-002-1001"' in text
    assert "Every claim needs at least one source URL" in text
    assert '"schema_version": 1' in text
    assert "neighborhood_uniformity" in text
    for vendor in ("Claude", "ChatGPT", "Gemini"):
        assert vendor not in text


# --- reading and checking the reply ------------------------------------------

def test_load_research_from_bare_json(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(reply()))
    assert research.load_research(path, PIN)["recommendation"]["verdict"] == "file"


def test_load_research_from_a_chat_reply_with_a_code_block(tmp_path):
    path = tmp_path / "r.md"
    path.write_text("Here you go:\n\n```json\n" + json.dumps(reply()) + "\n```\nGood luck!")
    assert research.load_research(path, PIN.replace("-", ""))["pin"] == PIN


def test_load_research_rejects_bad_json(tmp_path):
    path = tmp_path / "r.json"
    path.write_text("{nope")
    with pytest.raises(research.ResearchError, match="no JSON research reply found in the file: Expecting"):
        research.load_research(path, PIN)


def test_load_research_lists_every_problem(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(reply(pin="00-00-000-000-0000", schema_version=2)))
    with pytest.raises(research.ResearchError) as e:
        research.load_research(path, PIN)
    assert len(e.value.problems) == 2


def test_validate_accepts_a_good_reply():
    assert research.validate_research(reply(), PIN) == []


def test_validate_accepts_nulls_and_unknown_market():
    assert research.validate_research(reply(tax_estimate=None, market_context={
        "direction": "unknown", "summary": "", "sources": []}), PIN) == []


def test_validate_rejects_non_object():
    assert research.validate_research([], PIN) == ["the reply must be a JSON object"]


@pytest.mark.parametrize("mutate,expected", [
    (lambda d: d.update(researched_on="June 14"), "researched_on must be a YYYY-MM-DD date"),
    (lambda d: d.update(filing_windows="soon"), "filing_windows must be a list"),
    (lambda d: d["filing_windows"].append("x"), "filing_windows[2] must be an object"),
    (lambda d: d["filing_windows"][0].update(body="clerk"), "filing_windows[0].body is 'clerk'"),
    (lambda d: d["filing_windows"][0].update(status="maybe"), "filing_windows[0].status"),
    (lambda d: d["filing_windows"][0].update(tax_year="2027"), "tax_year must be a whole year"),
    (lambda d: d["filing_windows"][0].update(closes="07/15/2027"), "filing_windows[0].closes"),
    (lambda d: d["filing_windows"][0].update(sources=[]), "filing_windows[0].sources"),
    (lambda d: d["filing_windows"][0].update(sources=["cookcounty.gov"]), "filing_windows[0].sources"),
    (lambda d: d["accepted_arguments"].append(5), "accepted_arguments[2] must be an object"),
    (lambda d: d["accepted_arguments"][0].update(argument="vibes"), "accepted_arguments[0].argument"),
    (lambda d: d["accepted_arguments"][0].update(accepted="sometimes"), "accepted_arguments[0].accepted"),
    (lambda d: d["required_documents"].append("a form"), "required_documents[1] must be an object"),
    (lambda d: d["required_documents"][0].update(sources=None), "required_documents[0].sources"),
    (lambda d: d.update(tax_estimate=7.0), "tax_estimate must be an object or null"),
    (lambda d: d["tax_estimate"].update(tax_rate_percent=0.07 * 1000), "looks like a fraction or a typo"),
    (lambda d: d["tax_estimate"].update(equalization_factor=True), "equalization_factor must be a positive"),
    (lambda d: d["tax_estimate"].update(equalization_factor="2.9"), "equalization_factor must be a positive"),
    (lambda d: d["tax_estimate"].update(tax_rate_percent=-1), "tax_rate_percent must be a positive"),
    (lambda d: d.update(market_context="up"), "market_context must be an object or null"),
    (lambda d: d["market_context"].update(direction="sideways"), "market_context.direction"),
    (lambda d: d["market_context"].update(sources=[]), "market_context.sources"),
    (lambda d: d.update(recommendation=None), "recommendation is required"),
    (lambda d: d["recommendation"].update(verdict="maybe"), "recommendation.verdict"),
    (lambda d: d["recommendation"].update(reasons=[]), "recommendation.reasons"),
    (lambda d: d["recommendation"].update(suggested_desired_market_value="800k"),
     "suggested_desired_market_value must be a positive number"),
    (lambda d: d.update(caveats="none"), "caveats must be a list"),
])
def test_validate_rejects(mutate, expected):
    data = copy.deepcopy(reply())
    mutate(data)
    problems = research.validate_research(data, PIN)
    assert any(expected in p for p in problems), problems


# --- applying it -------------------------------------------------------------

def test_apply_open_window_allows_filing_and_fills_in_year_and_filer():
    d = apply()
    assert d.allow_filing_prompt and not d.blocked
    assert d.year == "2027" and d.filing_type == "Condo/Coop Assessment Appeal"
    assert ("The Board of Review doesn't accept the neighborhood uniformity argument: "
            "only buildings of 4 units or fewer") in d.warnings
    assert any("Board of Review window for tax year 2027: not_yet_open (opens 2027-09-01)" in n
               for n in d.notes)
    # (300,000 - 270,000) x 10% x 3.0 x 7% = 630
    assert d.annual_savings == pytest.approx(630)
    assert any("Market: rising" in n for n in d.notes)


def test_apply_cannot_turn_a_no_into_a_yes():
    d = apply(recommended=False)
    assert not d.allow_filing_prompt
    assert any("research can't change that" in b for b in d.blocked)


@pytest.mark.parametrize("verdict,label", [("do_not_file", "don't file"),
                                           ("get_appraisal", "get an appraisal first"),
                                           ("wait", "wait for a later window")])
def test_apply_blocks_on_a_cautious_verdict(verdict, label):
    data = reply()
    data["recommendation"]["verdict"] = verdict
    d = apply(data)
    assert not d.allow_filing_prompt and f"The research recommends: {label}." in d.blocked


def test_apply_blocks_without_an_assessor_window():
    data = reply(filing_windows=[reply()["filing_windows"][1]])
    d = apply(data)
    assert "The research found no Assessor filing window." in d.blocked


@pytest.mark.parametrize("window,status", [
    ({"status": "open", "closes": "2027-06-01"}, "closed"),          # date beats the label
    ({"status": "open", "opens": "2027-07-01"}, "not_yet_open"),
    ({"status": "unknown", "opens": None, "closes": None}, "unknown"),
])
def test_apply_trusts_dates_over_status(window, status):
    data = reply()
    data["filing_windows"][0].update(window)
    d = apply(data)
    assert not d.allow_filing_prompt
    assert any(f"({status};" in b for b in d.blocked)


def test_apply_uses_the_latest_assessor_window():
    data = reply()
    old = dict(data["filing_windows"][0], tax_year=2026, status="closed", filing_type_name=None)
    data["filing_windows"].append(old)
    assert apply(data).year == "2027"


def test_apply_blocks_when_the_assessor_rejects_every_argument():
    data = reply()
    data["accepted_arguments"][0]["accepted"] = "no"
    d = apply(data)
    assert "The Assessor doesn't accept any of the arguments this case rests on." in d.blocked
    assert any(w.startswith("The Assessor doesn't accept") for w in d.warnings)


def test_apply_warns_on_limited_acceptance():
    data = reply()
    data["accepted_arguments"][0].update(accepted="limited", conditions="")
    d = apply(data)
    assert d.allow_filing_prompt
    assert "The Assessor accepts the neighborhood uniformity argument only in limited cases." in d.warnings


def test_apply_raises_desired_value_to_a_more_conservative_suggestion():
    data = reply()
    data["recommendation"]["suggested_desired_market_value"] = 290000
    d = apply(data)
    assert d.desired_mv == 290000
    data["recommendation"]["suggested_desired_market_value"] = 350000   # above current: capped
    assert apply(data).desired_mv == 300000


def test_apply_only_offers_a_lower_value_unless_accepted():
    data = reply()
    data["recommendation"]["suggested_desired_market_value"] = 250000
    d = apply(data)
    assert d.desired_mv == 270000 and d.offered_lower_value == 250000
    d = apply(data, accept_lower_value=True)
    assert d.desired_mv == 250000 and d.offered_lower_value is None


def test_apply_warns_on_stale_research_and_passes_caveats_through():
    d = apply(reply(researched_on="2027-01-01", caveats=["Couldn't load the BOR site."]))
    assert any("over 30 days old" in w for w in d.warnings)
    assert "Research caveat: Couldn't load the BOR site." in d.warnings


def test_apply_without_optional_sections():
    d = apply(reply(tax_estimate=None, market_context=None, accepted_arguments=[]))
    assert d.annual_savings is None and d.allow_filing_prompt


def test_review_text_when_allowed_and_when_blocked():
    data = reply()
    allowed = research.review_text(apply(data), data)
    assert "Filing prompt: written, for tax year 2027, filing type \"Condo/Coop Assessment Appeal\"" in allowed
    assert "https://example.gov/calendar" in allowed and "https://example.gov/rates" in allowed
    assert "* Condo sales analysis (board_of_review)" in allowed

    data["recommendation"]["verdict"] = "wait"
    data["required_documents"] = []
    blocked = research.review_text(apply(data), data)
    assert "Filing prompt: NOT written." in blocked
    assert "Documents the research" not in blocked


def test_review_text_minimal():
    data = reply(filing_windows=[], accepted_arguments=[], required_documents=[], tax_estimate=None,
                 market_context=None, caveats=[])
    data["recommendation"]["sources"] = []
    d = research.ResearchDecision(allow_filing_prompt=True, desired_mv=1.0)
    text = research.review_text(d, data)
    assert "Sources cited" not in text and "Warnings" not in text


# --- lessons from the first real reply ---------------------------------------

def test_load_research_when_chat_copy_dropped_the_code_fences(tmp_path):
    """Copying out of a chat window keeps the word 'json' but loses the ```
    fences, leaving the object in the middle of prose (with {braces} in it)."""
    path = tmp_path / "r.md"
    path.write_text("Wait for 2027. Costs {roughly} nothing.\nDetails\njson\n"
                    + json.dumps(reply(), indent=2) + "\n")
    assert research.load_research(path, PIN)["recommendation"]["verdict"] == "file"


def test_load_research_with_no_reply_in_the_file(tmp_path):
    path = tmp_path / "r.md"
    path.write_text('Sorry, I can\'t browse. {"note": "nothing"}')
    with pytest.raises(research.ResearchError, match="no JSON research reply found"):
        research.load_research(path, PIN)
    path.write_text("no braces at all")
    with pytest.raises(research.ResearchError, match="no JSON research reply found in the file$"):
        research.load_research(path, PIN)


def test_unconfirmed_tax_inputs_are_allowed_and_skip_the_estimate():
    data = reply()
    data["tax_estimate"]["tax_rate_percent"] = None
    assert research.validate_research(data, PIN) == []
    d = apply(data)
    assert d.annual_savings is None
    assert "No tax saving estimate: the research couldn't confirm the tax rate percent." in d.notes


@pytest.mark.parametrize("name,expected", [
    ("Condo/Coop Assessment Appeal (2026)", ("Condo/Coop Assessment Appeal", False)),
    ("Condo/Coop Assessment Appeal (2027) -- expected name; not yet posted",
     ("Condo/Coop Assessment Appeal", True)),
    ("Condo/Coop Assessment Appeal (expected)", ("Condo/Coop Assessment Appeal", True)),
    ("Residential Assessment Appeal; probably", ("Residential Assessment Appeal", True)),
    ("Residential Assessment Appeal", ("Residential Assessment Appeal", False)),
    ("Real Estate Assessed Valuation Appeal (Condo/Coop)",
     ("Real Estate Assessed Valuation Appeal (Condo/Coop)", False)),
    ("Real Estate Assessed Valuation Appeal (Condo/Coop) (2027)",
     ("Real Estate Assessed Valuation Appeal (Condo/Coop)", False)),
    ("Condo/Coop Assessment Appeal (likely name)", ("Condo/Coop Assessment Appeal", True)),
    (None, (None, False)),
    ("", (None, False)),
])
def test_clean_filing_type(name, expected):
    assert research.clean_filing_type(name) == expected


def test_apply_warns_when_the_filing_type_is_a_guess():
    data = reply()
    data["filing_windows"][0]["filing_type_name"] = "Condo/Coop Assessment Appeal (2027) -- inferred"
    d = apply(data)
    assert d.filing_type == "Condo/Coop Assessment Appeal"
    assert any("is a guess" in w for w in d.warnings)


def test_board_of_review_window_notes():
    data = reply()
    data["filing_windows"][1].update(opens=None, closes=None)
    assert "Board of Review window for tax year 2027: not_yet_open." in apply(data).notes
    data["filing_windows"][1].update(opens="2027-09-01", closes="2027-09-30")
    assert ("Board of Review window for tax year 2027: not_yet_open (opens 2027-09-01, "
            "closes 2027-09-30).") in apply(data).notes


def test_decision_savings_needs_both_tax_inputs():
    d = research.ResearchDecision(allow_filing_prompt=True, desired_mv=1.0)
    assert d.savings(10000) is None
    d.tax_rate_percent, d.equalization_factor = 7.0, 3.0
    assert d.savings(10000) == pytest.approx(210)
    assert d.savings(-5) == 0
